from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sta_fw.dashboard import history_page
from sta_fw.database import database_path, ensure_database

from .test_dashboard_history_store import OWN, RESULTS, seed_run


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = database_path(tmp_path / "work")
    ensure_database(path)
    seed_run(path, OWN, results=RESULTS)
    return path


def test_no_missing_tests_note_when_the_test_list_cannot_be_read(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(_path: Path) -> list[object]:
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(history_page, "read_current_cases", unreadable)
    assert history_page.missing_tests_by_run(db_path, [OWN]) == {}


def test_no_missing_tests_note_before_the_test_list_was_ever_saved(db_path: Path) -> None:
    assert history_page.missing_tests_by_run(db_path, [OWN]) == {}
