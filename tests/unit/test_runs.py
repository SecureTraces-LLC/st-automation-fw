from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from sta_fw.records import RESULT_STATUSES
from sta_fw.runs import (
    current_machine,
    current_os_user,
    is_run_id,
    is_run_in_month,
    make_run_id,
    run_files_dir,
    run_month,
    run_started_at,
    safe_machine_name,
    safe_name_part,
)


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("QA-LAPTOP-3", "QA-LAPTOP-3"),
        ("qa laptop.corp/3", "qa-laptop-corp-3"),
        ("..//  ", "machine"),
        ("", "machine"),
        ("a" * 40, "a" * 30),
        ("ab" + "-" * 27 + "cd", "ab-cd"),
        ("Rechner-Müller", "Rechner-M-ller"),
    ],
    ids=[
        "plain",
        "spaces-dots-slashes",
        "only-separators",
        "empty",
        "too-long",
        "dash-run",
        "non-ascii",
    ],
)
def test_safe_machine_name(machine: str, expected: str) -> None:
    assert safe_machine_name(machine) == expected


def test_make_run_id_uses_utc_time_machine_and_six_random_characters() -> None:
    local = timezone(timedelta(hours=5, minutes=30))
    now = datetime(2026, 12, 17, 3, 15, 0, tzinfo=local)

    run_id = make_run_id(now, "qa laptop.3", random.Random(7))  # noqa: S311 - a fixed seed for a repeatable test

    stamp, machine, suffix = run_id.split("_")
    assert stamp == "20261216T214500Z"
    assert machine == "qa-laptop-3"
    assert len(suffix) == 6
    assert suffix.isalnum()
    assert suffix == suffix.lower()
    assert is_run_id(run_id)


def test_make_run_id_differs_between_calls() -> None:
    now = datetime(2026, 12, 16, 10, 15, tzinfo=UTC)
    assert make_run_id(now, "m") != make_run_id(now, "m")


@pytest.mark.parametrize(
    "value",
    [
        "20261216T101500Z_QA_k3f9qa\n",
        "20261216T101500Z_QA_K3F9QA",
        "20261216T101500Z_QA_k3f9q",
        "20261216T101500_QA_k3f9qa",
        "20261216T101500Z_Q A_k3f9qa",
        "../20261216T101500Z_QA_k3f9qa",
        f"20261216T101500Z_{'a' * 31}_k3f9qa",
    ],
    ids=["newline", "upper-suffix", "short-suffix", "no-z", "space", "path", "machine-too-long"],
)
def test_is_run_id_refuses_malformed(value: str) -> None:
    assert not is_run_id(value)


def test_run_files_dir_groups_by_utc_month(tmp_path: Path) -> None:
    run_id = "20261216T101500Z_QA-LAPTOP-3_k3f9qa"

    assert run_month(run_id) == "2026-12"
    assert run_files_dir(tmp_path, run_id) == tmp_path / "runs" / "2026-12" / run_id


def test_run_month_refuses_a_non_run_id() -> None:
    with pytest.raises(ValueError, match="not a run id"):
        run_month("2026-12")


@pytest.mark.parametrize("stamp", ["20260229T101500", "20261216T246000", "00001216T101500"])
def test_run_id_refuses_impossible_timestamp(stamp: str) -> None:
    run_id = f"{stamp}Z_QA_k3f9qa"
    assert not is_run_id(run_id)
    with pytest.raises(ValueError, match="not a run id"):
        run_month(run_id)


@pytest.mark.parametrize(
    ("name", "fallback", "expected"),
    [
        ("Alice Smith", "user", "Alice-Smith"),
        ("--a__b--", "user", "a-b"),
        ("é€", "user", "user"),
        ("", "machine", "machine"),
        ("x" * 29 + "-yz", "user", "x" * 29),
    ],
    ids=["spaces", "dashes", "nothing-left", "empty", "cut-at-30"],
)
def test_safe_name_part_cleans_and_falls_back(name: str, fallback: str, expected: str) -> None:
    assert safe_name_part(name, fallback=fallback) == expected


def test_current_os_user_falls_back_when_the_lookup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> str:
        raise OSError("no user")

    monkeypatch.setattr("getpass.getuser", fail)
    assert current_os_user() == "unknown"
    monkeypatch.setattr("getpass.getuser", lambda: "")
    assert current_os_user() == "unknown"
    monkeypatch.setattr("getpass.getuser", lambda: "alice")
    assert current_os_user() == "alice"


def test_current_machine_falls_back_for_an_empty_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.node", lambda: "")
    assert current_machine() == "unknown"


def test_run_started_at_reads_the_stamp_make_run_id_writes() -> None:
    started = datetime(2026, 12, 16, 10, 15, 30, tzinfo=UTC)
    run_id = make_run_id(started, "HOST")
    assert run_started_at(run_id) == started
    with pytest.raises(ValueError, match="not a run id"):
        run_started_at("20261216T101530Z")


@pytest.mark.parametrize(
    ("run_id", "month", "expected"),
    [
        ("20261216T101500Z_HOST_abc123", "2026-12", True),
        ("20261216T101500Z_HOST_abc123", "2026-11", False),
        ("not-a-run", "2026-12", False),
    ],
    ids=["same-month", "other-month", "not-a-run-id"],
)
def test_is_run_in_month(run_id: str, month: str, expected: bool) -> None:
    assert is_run_in_month(run_id, month) is expected


def test_result_statuses_are_the_stored_names_in_display_order() -> None:
    assert RESULT_STATUSES == ("passed", "failed", "error", "skipped", "stopped", "not run")
