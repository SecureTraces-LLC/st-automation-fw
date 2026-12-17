"""What a dashboard page loads first: the project, its folders, and the work-folder gate."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sta_fw.config import CONFIG_READ_ERROR, ConfigError, Project, load_project
from sta_fw.dashboard.display import display_masker, hide_paths
from sta_fw.database import database_path
from sta_fw.folders import Folders, folder_problems, resolve_folders, work_folder_message
from sta_fw.masking import Masker

DASHBOARD_TITLE = "Automation dashboard"
HISTORY_READ_MESSAGE = "Could not read the run history on this computer. Check Setup and try again."


def load_configuration(
    project_root: Path, environ: Mapping[str, str] = os.environ
) -> tuple[Project | None, Folders | None, str | None]:
    """The project and its folders, or the configuration problem to show instead."""
    try:
        project = load_project(project_root)
    except ConfigError as exc:
        return None, None, str(exc)
    except OSError:
        return None, None, CONFIG_READ_ERROR
    try:
        folders = resolve_folders(project, environ=environ)
    except ConfigError as exc:
        return project, None, str(exc)
    except OSError:
        return project, None, CONFIG_READ_ERROR
    return project, folders, None


def work_folder_problem(
    folders: Folders, project_root: Path, environ: Mapping[str, str] = os.environ
) -> str | None:
    """Why the work folder cannot hold the run history, or None when it can."""
    return work_folder_message(folder_problems(folders, project_root, environ=environ))


@dataclass(frozen=True)
class PageSources:
    project: Project
    folders: Folders
    masker: Masker

    @property
    def title(self) -> str:
        return self.masker.mask_whole(self.project.settings.name)

    @property
    def db_path(self) -> Path:
        return database_path(self.folders.work)


class PageSourcesError(Exception):
    """A page cannot read the run history; `message` is safe to show."""

    def __init__(self, message: str, project: Project | None, title: str) -> None:
        super().__init__(message)
        self.message = message
        self.project = project
        self.title = title


def load_page_sources(project_root: Path, environ: Mapping[str, str] = os.environ) -> PageSources:
    """The project, folders and display masker of a page that reads the run history.

    Raises PageSourcesError when the configuration cannot be read or the work folder cannot
    be used.
    """
    project, folders, error = load_configuration(project_root, environ)
    settings_problem = f"{error or CONFIG_READ_ERROR}. Check the project settings in Setup."
    if project is None:
        raise PageSourcesError(settings_problem, None, DASHBOARD_TITLE)
    masker = display_masker(project, environ)
    title = masker.mask_whole(project.settings.name)
    if folders is None:
        raise PageSourcesError(hide_paths(masker, settings_problem), project, title)
    problem = work_folder_problem(folders, project.root, environ)
    if problem is not None:
        raise PageSourcesError(
            hide_paths(masker, f"{problem}. Check the work folder in Setup."), project, title
        )
    return PageSources(project, folders, masker)
