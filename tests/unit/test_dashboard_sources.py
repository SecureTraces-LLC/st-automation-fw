from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import pytest

from sta_fw.config import CONFIG_READ_ERROR, Project
from sta_fw.dashboard import history_page
from sta_fw.dashboard.catalogue_store import load_cases_snapshot
from sta_fw.dashboard.sources import (
    DASHBOARD_TITLE,
    PageSourcesError,
    load_configuration,
    load_page_sources,
)
from sta_fw.database import database_path, ensure_database
from sta_fw.markers import CatalogueEntry

_INSIDE_PROJECT = (
    "The work folder cannot be used: Work folder must not be inside the project folder. "
    "Check the work folder in Setup."
)


def _project(root: Path, *, name: str = "Demo Shop") -> Path:
    (root / "apps" / "shop").mkdir(parents=True)
    (root / "environments").mkdir(parents=True)
    (root / "automation.yaml").write_text(f"name: {name}\n", encoding="utf-8")
    (root / "environments" / "qa.yaml").write_text(
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [SHOP_TOKEN]\n",
        encoding="utf-8",
    )
    return root


def _environ(tmp_path: Path, work: Path | None = None, **extra: str) -> dict[str, str]:
    return {
        "STA_FW_WORK_FOLDER": str(work or tmp_path / "work"),
        "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output"),
        **extra,
    }


def test_page_sources_of_a_usable_project(tmp_path: Path) -> None:
    root = _project(tmp_path / "project")

    sources = load_page_sources(root, _environ(tmp_path))

    assert sources.project.settings.name == "Demo Shop"
    assert sources.title == "Demo Shop"
    assert sources.db_path == database_path(tmp_path / "work")


def test_a_bad_configuration_is_shown_with_the_dashboard_title(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "automation.yaml").write_text("name: X\nunknown: 1\n", encoding="utf-8")

    with pytest.raises(PageSourcesError) as caught:
        load_page_sources(root, _environ(tmp_path))

    assert caught.value.project is None
    assert caught.value.title == DASHBOARD_TITLE
    assert "automation.yaml" in caught.value.message


def test_an_unreadable_configuration_names_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(_root: Path) -> Project:
        raise PermissionError(f"{tmp_path}/automation.yaml")

    monkeypatch.setattr("sta_fw.dashboard.sources.load_project", unreadable)

    with pytest.raises(PageSourcesError) as caught:
        load_page_sources(tmp_path, _environ(tmp_path))
    assert caught.value.message == f"{CONFIG_READ_ERROR}. Check the project settings in Setup."
    assert load_configuration(tmp_path, _environ(tmp_path)) == (None, None, CONFIG_READ_ERROR)


def test_a_work_folder_that_blocks_runs_is_refused_with_every_reason_and_a_masked_title(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path / "project", name="Shop synthetic-token")
    environ = _environ(tmp_path, root / "work", SHOP_TOKEN="synthetic-token")

    with pytest.raises(PageSourcesError) as caught:
        load_page_sources(root, environ)

    assert caught.value.message == _INSIDE_PROJECT
    assert caught.value.project is not None
    assert caught.value.title == "Shop ****"
    assert not (root / "work").exists()


def test_cases_and_history_show_the_same_work_folder_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path / "project")
    environ = _environ(tmp_path, root / "work")
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        raise AssertionError("must not collect")

    cases = load_cases_snapshot(root, environ=environ, collector=collector)
    with pytest.raises(PageSourcesError) as history:
        history_page._load_view(root, 0, sync=False)

    assert cases.error == _INSIDE_PROJECT
    assert history.value.message == _INSIDE_PROJECT


def test_history_reports_an_unsafe_database_before_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path / "project")
    for name, value in _environ(tmp_path).items():
        monkeypatch.setenv(name, value)
    db_path = database_path(tmp_path / "work")
    ensure_database(db_path)
    assert not history_page._load_view(root, 0, sync=False).snapshot.runs
    try:
        os.link(db_path, tmp_path / "second-name.sqlite")
    except OSError:
        pytest.skip("Hard links are unavailable on this filesystem")

    with pytest.raises(PageSourcesError, match=r"must be a regular file.*Check the work folder"):
        history_page._load_view(root, 0, sync=False)
