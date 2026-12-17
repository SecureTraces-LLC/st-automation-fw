from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from sta_fw import allure_export
from sta_fw.config import EnvironmentConfig, Project, ProjectSettings
from sta_fw.masking import MASK, Masker
from sta_fw.published_run import PublishedRunRow


def _project(root: Path) -> Project:
    return Project(
        root=root,
        settings=ProjectSettings(name="Demo"),
        environments={
            "qa": EnvironmentConfig.model_validate({"apps": {"shop": {"secrets": ["QA_TOKEN"]}}}),
            "prod": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["PROD_TOKEN"]}}}
            ),
        },
        apps=("shop",),
    )


def _run(environment: str) -> PublishedRunRow:
    return cast(PublishedRunRow, SimpleNamespace(environment=environment))


_ENVIRON = {"QA_TOKEN": "qa-token-value", "PROD_TOKEN": "prod-token-value"}


def test_report_of_a_known_environment_masks_that_environments_secrets(tmp_path: Path) -> None:
    masker = allure_export._report_masker(_project(tmp_path), _run("qa"), _ENVIRON)

    assert masker.mask("qa-token-value prod-token-value") == f"{MASK} prod-token-value"


def test_report_of_an_unknown_environment_uses_the_project_masker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    built = Masker(["sentinel-value"])
    calls: list[tuple[Project, object]] = []

    def project_masker(given: Project, environ: object) -> Masker:
        calls.append((given, environ))
        return built

    monkeypatch.setattr(allure_export, "project_masker", project_masker)

    assert allure_export._report_masker(project, _run("staging"), _ENVIRON) is built
    assert calls == [(project, _ENVIRON)]
