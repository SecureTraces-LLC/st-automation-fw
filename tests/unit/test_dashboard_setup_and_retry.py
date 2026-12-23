from __future__ import annotations

import platform
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from sta_fw.config import ConfigError, load_project
from sta_fw.dashboard import auto_retry, upgrade_guard
from sta_fw.dashboard.auto_retry import flaky_cases, is_retry_label, plan_retry, retry_label
from sta_fw.dashboard.setup_editors import secret_rows
from sta_fw.dashboard.upgrade_guard import RunningDashboard, UpdateWatch, code_fingerprint
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.runner import RunRequest
from sta_fw.secrets import write_dotenv_values

from .test_dashboard_history_store import OWN, RESULTS, seed_run

RETRY = "20261110T111500Z_HOST_rrrrrr"


@pytest.mark.parametrize(
    "value",
    ["plain", "with space", "it's", 'quote"d', "back\\slash\\'mix", "#not-a-comment", "${HOME}"],
)
def test_written_values_read_back_exactly(tmp_path: Path, value: str) -> None:
    write_dotenv_values(tmp_path, {"SHOP_PASSWORD": value})
    assert dotenv_values(tmp_path / ".env", interpolate=False)["SHOP_PASSWORD"] == value


def test_writing_keeps_other_lines_and_replaces_in_place(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "# shop sign-in\nSHOP_USER=tester\nSHOP_PASSWORD=old\nOTHER=1\nSHOP_PASSWORD=older\n",
        encoding="utf-8",
    )
    write_dotenv_values(tmp_path, {"SHOP_PASSWORD": "new", "API_KEY": "k"})
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        "# shop sign-in\nSHOP_USER=tester\nSHOP_PASSWORD='new'\nOTHER=1\nAPI_KEY='k'\n"
    )


@pytest.mark.parametrize(
    ("name", "value"), [("lower", "x"), ("1BAD", "x"), ("OK", "two\nlines"), ("OK", "a\rb")]
)
def test_writing_refuses_bad_names_and_multi_line_values_without_echoing_them(
    tmp_path: Path, name: str, value: str
) -> None:
    with pytest.raises(ConfigError) as caught:
        write_dotenv_values(tmp_path, {name: value})
    assert value not in str(caught.value)
    assert not (tmp_path / ".env").exists()


def test_secret_rows_follow_the_run_precedence(tmp_path: Path) -> None:
    (tmp_path / "apps/shop").mkdir(parents=True)
    (tmp_path / "environments").mkdir()
    (tmp_path / "automation.yaml").write_text("name: Shop\n", encoding="utf-8")
    for env, names in (("qa", "[SHOP_PASSWORD, API_KEY]"), ("uat", "[SHOP_PASSWORD, UAT_TOKEN]")):
        (tmp_path / f"environments/{env}.yaml").write_text(
            f"apps:\n  shop:\n    secrets: {names}\n", encoding="utf-8"
        )
    rows = secret_rows(
        load_project(tmp_path), {"UAT_TOKEN": "from-computer"}, {"API_KEY": "saved", "X": None}
    )
    assert [(row.name, row.environments, row.source) for row in rows] == [
        ("SHOP_PASSWORD", ("qa", "uat"), "missing"),
        ("API_KEY", ("qa",), "saved"),
        ("UAT_TOKEN", ("uat",), "computer"),
    ]


@pytest.fixture
def retry_db(tmp_path: Path) -> Path:
    db_path = database_path(tmp_path / "work")
    ensure_database(db_path)
    seed_run(db_path, OWN, results=RESULTS, machine=platform.node() or "unknown")
    return db_path


def _request(tmp_path: Path, label: str = "Suite: Smoke") -> RunRequest:
    return RunRequest(tmp_path, "qa", (("ORD-1", ""),), label, parallel_limit=2)


def _catalogue(monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[str, str]]) -> None:
    snapshot = SimpleNamespace(
        error=None, project=object(), cases=[SimpleNamespace(pair=pair) for pair in pairs]
    )
    monkeypatch.setattr(auto_retry, "load_cases_snapshot", lambda _root: snapshot)


def test_a_failed_run_is_retried_once_with_only_its_failed_cases(
    tmp_path: Path, retry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalogue(monkeypatch, [("ORD-1", ""), ("ORD-2", "small"), ("ORD-2", "large")])
    retry = plan_retry(_request(tmp_path), OWN, retry_db)
    assert retry is not None
    assert retry.selection == (("ORD-1", ""), ("ORD-2", "small"))
    assert retry.label == retry_label(OWN)
    assert (retry.environment, retry.parallel_limit) == ("qa", 2)
    assert is_retry_label(retry.label)
    assert plan_retry(retry, OWN, retry_db) is None


@pytest.mark.parametrize("state", ["passed", "stopped", "interrupted", "running"])
def test_runs_that_did_not_fail_on_their_own_are_not_retried(
    tmp_path: Path, retry_db: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    _catalogue(monkeypatch, [("ORD-1", "")])
    with closing(connect_database(retry_db)) as conn:
        conn.execute("UPDATE runs SET state = ? WHERE run_id = ?", (state, OWN))
    assert plan_retry(_request(tmp_path), OWN, retry_db) is None


def test_cases_that_needed_a_person_are_not_retried(
    tmp_path: Path, retry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalogue(monkeypatch, [("ORD-1", ""), ("ORD-2", "small")])
    with closing(connect_database(retry_db)) as conn:
        conn.execute(
            "UPDATE results SET failure_message = ? WHERE run_id = ? AND case_id = 'ORD-1'",
            ("Needs a person: Signing in did not finish within 20s", OWN),
        )
    retry = plan_retry(_request(tmp_path), OWN, retry_db)
    assert retry is not None
    assert retry.selection == (("ORD-2", "small"),)


def test_no_retry_when_the_failed_cases_are_gone(
    tmp_path: Path, retry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalogue(monkeypatch, [("ORD-9", "")])
    assert plan_retry(_request(tmp_path), OWN, retry_db) is None


def test_cases_that_pass_on_the_retry_are_flaky(retry_db: Path) -> None:
    assert flaky_cases(retry_db, OWN) == frozenset()
    seed_run(
        retry_db,
        RETRY,
        started_at="2026-11-10T11:15:00Z",
        selection=retry_label(OWN),
        results=(("ORD-1", "", "passed"), ("ORD-2", "small", "failed")),
    )
    assert flaky_cases(retry_db, OWN) == frozenset({("ORD-1", "")})


def test_fingerprint_changes_when_a_framework_file_changes(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    module = package / "mod.py"
    module.write_text("x = 1\n", encoding="utf-8")
    (package / "notes.txt").write_text("ignored", encoding="utf-8")
    lock = tmp_path / "uv.lock"
    before = code_fingerprint(package, (lock,))
    (package / "notes.txt").write_text("still ignored", encoding="utf-8")
    assert code_fingerprint(package, (lock,)) == before
    module.write_text("x = 22\n", encoding="utf-8")
    after_code = code_fingerprint(package, (lock,))
    assert after_code != before
    lock.write_text("lock", encoding="utf-8")
    assert code_fingerprint(package, (lock,)) != after_code


def test_update_watch_reports_a_change_and_keeps_reporting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prints = iter(["a", "b", "a"])
    monkeypatch.setattr(upgrade_guard, "_project_fingerprint", lambda _root: next(prints))
    monkeypatch.setattr(upgrade_guard, "_CHECK_EVERY_S", 0.0)
    watch = UpdateWatch()
    assert not watch.changed()
    watch.start(tmp_path)
    assert watch.changed()
    assert watch.changed()


def test_a_second_start_opens_the_running_dashboard_or_explains_an_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_guard, "_project_fingerprint", lambda _root: "new")
    monkeypatch.setattr(upgrade_guard, "find_running", lambda _root: None)
    assert upgrade_guard.start_problem(tmp_path) == (None, None)

    same = RunningDashboard(8123, "new")
    monkeypatch.setattr(upgrade_guard, "find_running", lambda _root: same)
    assert upgrade_guard.start_problem(tmp_path) == (same, None)

    old = RunningDashboard(8123, "old")
    monkeypatch.setattr(upgrade_guard, "find_running", lambda _root: old)
    running, problem = upgrade_guard.start_problem(tmp_path)
    assert running == old
    assert problem is not None
    assert "http://127.0.0.1:8123/" in problem
    assert "Close that dashboard" in problem


def test_an_instance_file_without_a_live_dashboard_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_guard, "instance_file", lambda _root: tmp_path / "i.json")
    assert upgrade_guard.find_running(tmp_path) is None
    token = upgrade_guard.record_instance(tmp_path, 1, "print")
    assert (tmp_path / "i.json").is_file()
    assert upgrade_guard.find_running(tmp_path) is None
    upgrade_guard.forget_instance(tmp_path, "someone else's")
    assert (tmp_path / "i.json").is_file()
    upgrade_guard.forget_instance(tmp_path, token)
    assert not (tmp_path / "i.json").exists()
