"""The Cases page's data: the catalogue refresh, the case tree, filters and the pre-run summary."""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from sta_fw import records
from sta_fw.backup import ensure_project_database
from sta_fw.catalogue import CatalogueError, collect_catalogue
from sta_fw.config import NO_SCREENSHOTS_TAG, ConfigError, Project
from sta_fw.dashboard.display import hide_paths
from sta_fw.dashboard.sources import HISTORY_READ_MESSAGE, PageSourcesError, load_page_sources
from sta_fw.database import (
    DatabaseError,
    connect_readonly,
    register_utc_timestamp,
)
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker, project_masker, secret_variant_problem
from sta_fw.recorder import RunRecorder
from sta_fw.run_request import blocking_problems, parallel_limit_bounds
from sta_fw.selection import Suite, SuiteError, load_suites, resolve_suite

type Pair = tuple[str, str]
type TreeLevel = Literal["area", "workflow", "scenario", "case", "variant"]

NO_RESULT = "none"
RESULT_STATUSES = tuple(status for status in records.RESULT_STATUSES if status != "not run")

# Match traceback paths without treating URLs or project-relative paths as absolute.
_ABSOLUTE_DIRS = re.compile(
    r"""(?<![\w:./\\])(?:[A-Za-z]:[/\\]+|[/\\]{2})"""
    r"""(?:[^/\\\r\n'":<>]+[/\\]+)*"""
    r"""|(?<![\w:./\\])/(?:[^/\s'"<>]+/)*"""
)
_QUOTED_POSIX_DIRS = re.compile(r"""(?<=['"])/(?:[^/\r\n'"]+/)*""")


class Collector(Protocol):
    def __call__(
        self, project_root: Path, *, environ: Mapping[str, str]
    ) -> list[CatalogueEntry]: ...


@dataclass(frozen=True)
class CaseRow:
    case_id: str
    variant_id: str
    node_id: str
    area: str
    workflow: str
    scenario: str
    area_title: str
    workflow_title: str
    scenario_title: str
    case_title: str
    tags: tuple[str, ...]
    refs: tuple[tuple[str, str], ...]
    apps: tuple[str, ...]
    serial_key: str | None
    serial_order: int | None
    file: str
    line: int
    last_result: str | None = None

    @property
    def pair(self) -> Pair:
        return (self.case_id, self.variant_id)

    def to_entry(self) -> CatalogueEntry:
        return CatalogueEntry(
            case_id=self.case_id,
            variant_id=self.variant_id,
            node_id=self.node_id,
            area=self.area,
            workflow=self.workflow,
            area_title=self.area_title,
            workflow_title=self.workflow_title,
            scenario_title=self.scenario_title,
            case_title=self.case_title,
            tags=list(self.tags),
            refs=list(self.refs),
            serial_key=self.serial_key,
            serial_order=self.serial_order,
            apps=list(self.apps),
            file=self.file,
            line=self.line,
        )


@dataclass(frozen=True)
class CasesSnapshot:
    title: str
    project: Project | None
    cases: tuple[CaseRow, ...] = ()
    suites: dict[str, Suite] = field(default_factory=dict[str, Suite])
    error: str | None = None
    suites_error: str | None = None
    suite_selections: dict[str, tuple[Pair, ...] | str] = field(default_factory=dict)


def _by_case(rows: Iterable[sqlite3.Row]) -> dict[Pair, list[sqlite3.Row]]:
    grouped: dict[Pair, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault((str(row["case_id"]), str(row["variant_id"])), []).append(row)
    return grouped


def read_current_cases(db_path: Path) -> list[CaseRow]:
    """The cases not marked removed, in file order, each with its latest finished result."""
    with contextlib.closing(connect_readonly(db_path)) as conn:
        case_rows = conn.execute(
            "SELECT * FROM cases WHERE removed = 0 ORDER BY file, line, rowid"
        ).fetchall()
        tags = _by_case(conn.execute("SELECT * FROM case_tags ORDER BY rowid"))
        refs = _by_case(conn.execute("SELECT * FROM case_refs ORDER BY rowid"))
        apps = _by_case(conn.execute("SELECT * FROM case_apps ORDER BY rowid"))
        # Imported results keep the ISO form they were written in, so the instants are compared.
        register_utc_timestamp(conn)
        last = {
            (str(row["case_id"]), str(row["variant_id"])): str(row["status"])
            for row in conn.execute(
                "SELECT case_id, variant_id, status FROM ("
                " SELECT case_id, variant_id, status, ROW_NUMBER() OVER ("
                "  PARTITION BY case_id, variant_id"
                "  ORDER BY utc_timestamp(finished_at) DESC, rowid DESC) AS newest"
                " FROM results WHERE finished_at IS NOT NULL AND status != 'not run'"
                ") WHERE newest = 1"
            )
        }
    cases: list[CaseRow] = []
    for row in case_rows:
        pair = (str(row["case_id"]), str(row["variant_id"]))
        cases.append(
            CaseRow(
                case_id=pair[0],
                variant_id=pair[1],
                node_id=str(row["node_id"]),
                area=str(row["area"]),
                workflow=str(row["workflow"]),
                scenario=str(row["scenario"]),
                area_title=str(row["area_title"]),
                workflow_title=str(row["workflow_title"]),
                scenario_title=str(row["scenario_title"]),
                case_title=str(row["case_title"]),
                tags=tuple(str(tag["tag"]) for tag in tags.get(pair, [])),
                refs=tuple((str(ref["key"]), str(ref["value"])) for ref in refs.get(pair, [])),
                apps=tuple(str(app["app"]) for app in apps.get(pair, [])),
                serial_key=None if row["serial_key"] is None else str(row["serial_key"]),
                serial_order=None if row["serial_order"] is None else int(row["serial_order"]),
                file=str(row["file"]),
                line=int(row["line"]),
                last_result=last.get(pair),
            )
        )
    return cases


def _collection_error(masker: Masker, text: str) -> str:
    relative = hide_paths(masker, text)
    return _ABSOLUTE_DIRS.sub("", _QUOTED_POSIX_DIRS.sub("", relative))


def _collect(
    project: Project,
    masker: Masker,
    collector: Collector,
    environ: Mapping[str, str],
    messages: list[str],
) -> list[CatalogueEntry] | None:
    """The fresh catalogue when it may be recorded, else None with the reason in `messages`."""
    try:
        catalogue = collector(project.root, environ=environ)
    except CatalogueError as exc:
        messages.append(
            "Could not refresh the case list. Showing the last saved list. "
            + _collection_error(masker, str(exc))
        )
        return None
    secret_variants = [
        entry.case_id for entry in catalogue if masker.contains_secret(entry.variant_id)
    ]
    if secret_variants:
        # A variant id keys the history and is never masked, so it must never be stored.
        messages.append(
            "Could not update cases. Showing the last saved list. "
            + secret_variant_problem(secret_variants)
        )
        return None
    return catalogue


def load_cases_snapshot(
    project_root: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    collector: Collector = collect_catalogue,
) -> CasesSnapshot:
    """Collects the catalogue, records it (marking vanished cases removed) and reads it back.

    A failed collection leaves the recorded catalogue as it was and is reported in `error`.
    """
    try:
        sources = load_page_sources(project_root, environ)
    except PageSourcesError as exc:
        return CasesSnapshot(title=exc.title, project=exc.project, error=exc.message)
    project, folders, title, db_path = (
        sources.project,
        sources.folders,
        sources.title,
        sources.db_path,
    )
    messages: list[str] = []
    catalogue: list[CatalogueEntry] | None = None
    try:
        masker = project_masker(project, environ)
    except ConfigError as exc:
        # Without the secret values no variant id can be checked, so nothing is recorded.
        masker = Masker([], project.root)
        messages.append(f"Cases were not updated: {exc}")
    else:
        catalogue = _collect(project, masker, collector, environ, messages)
    if catalogue is not None:
        try:
            ensure_project_database(folders)
            # A catalogue refresh records no run; the recorder's run id is never written.
            RunRecorder(db_path, "", folders.work, masker).upsert_catalogue(
                catalogue, mark_missing_removed=True
            )
        except DatabaseError as exc:
            messages.append(str(exc))
            catalogue = None
        except sqlite3.Error, OSError:
            messages.append(HISTORY_READ_MESSAGE)
            catalogue = None

    cases: list[CaseRow] = []
    if db_path.is_file():
        try:
            cases = read_current_cases(db_path)
        except sqlite3.Error, OSError:
            messages.append(HISTORY_READ_MESSAGE)
            catalogue = None

    suites: dict[str, Suite] = {}
    suites_error: str | None = None
    try:
        suites = load_suites(project)
    except ConfigError as exc:
        suites_error = str(exc)
    except OSError:
        suites_error = "Could not read the suites folder. Check the folder and refresh cases."

    suite_selections: dict[str, tuple[Pair, ...] | str] = {}
    for key, suite in suites.items():
        if catalogue is None:
            suite_selections[key] = (
                "Select Refresh cases and fix any errors before running this suite."
            )
        else:
            try:
                suite_selections[key] = tuple(resolve_suite(suite, catalogue))
            except SuiteError as exc:
                suite_selections[key] = masker.mask_whole(
                    f"{exc}. Check the suite settings, then select Refresh cases."
                )
        suites[key] = suite.model_copy(update={"name": masker.mask_whole(suite.name)})

    return CasesSnapshot(
        title=title,
        project=project,
        cases=tuple(cases),
        suites=suites,
        error=" ".join(dict.fromkeys(messages)) or None,
        suites_error=None if suites_error is None else hide_paths(masker, suites_error),
        suite_selections=suite_selections,
    )


@dataclass(frozen=True)
class CaseFilter:
    tags: frozenset[str] = frozenset()
    ref_key: str | None = None
    ref_value: str | None = None
    app: str | None = None
    last_result: str | None = None

    def matches(self, case: CaseRow) -> bool:
        if not self.tags.issubset(case.tags):
            return False
        if self.ref_key is not None:
            values = {value for key, value in case.refs if key == self.ref_key}
            if not values or (self.ref_value is not None and self.ref_value not in values):
                return False
        if self.app is not None and self.app not in case.apps:
            return False
        if self.last_result is not None:
            result = NO_RESULT if case.last_result is None else case.last_result
            if result != self.last_result:
                return False
        return True


def filter_cases(cases: Iterable[CaseRow], case_filter: CaseFilter) -> list[CaseRow]:
    return [case for case in cases if case_filter.matches(case)]


@dataclass(frozen=True)
class FilterOptions:
    tags: tuple[str, ...]
    references: dict[str, tuple[str, ...]]
    apps: tuple[str, ...]


def filter_options(cases: Iterable[CaseRow]) -> FilterOptions:
    tags: set[str] = set()
    refs: dict[str, set[str]] = {}
    apps: set[str] = set()
    for case in cases:
        tags.update(case.tags)
        apps.update(case.apps)
        for key, value in case.refs:
            refs.setdefault(key, set()).add(value)
    return FilterOptions(
        tags=tuple(sorted(tags)),
        references={key: tuple(sorted(refs[key])) for key in sorted(refs)},
        apps=tuple(sorted(apps)),
    )


@dataclass
class TreeNode:
    key: str
    level: TreeLevel
    title: str
    label: str
    pairs: tuple[Pair, ...] = ()
    children: list[TreeNode] = field(default_factory=list)


def _child(
    parent: list[TreeNode],
    index: dict[str, TreeNode],
    key: str,
    level: TreeLevel,
    title: str,
    label: str | None = None,
) -> TreeNode:
    node = index.get(key)
    if node is None:
        node = TreeNode(key=key, level=level, title=title, label=title if label is None else label)
        index[key] = node
        parent.append(node)
    return node


def build_tree(cases: Iterable[CaseRow]) -> list[TreeNode]:
    """Area > Workflow > Scenario > Case > variant, in the order the cases first appear."""
    roots: list[TreeNode] = []
    index: dict[str, TreeNode] = {}
    rows = list(cases)
    variant_cases = {case.case_id for case in rows if case.variant_id}
    for case in rows:
        # NUL cannot appear in a name, so keys of different levels and names never collide.
        area = _child(roots, index, f"a\0{case.area}", "area", case.area_title)
        workflow = _child(
            area.children,
            index,
            f"w\0{case.area}\0{case.workflow}",
            "workflow",
            case.workflow_title,
        )
        scenario = _child(
            workflow.children,
            index,
            f"s\0{case.area}\0{case.workflow}\0{case.scenario}",
            "scenario",
            case.scenario_title,
        )
        case_node = _child(
            scenario.children,
            index,
            f"c\0{case.case_id}",
            "case",
            f"{case.case_title} ({case.case_id})",
        )
        touched = [area, workflow, scenario, case_node]
        if case.case_id in variant_cases:
            variant_title = case.variant_id or "No version specified"
            touched.append(
                _child(
                    case_node.children,
                    index,
                    f"v\0{case.case_id}\0{case.variant_id}",
                    "variant",
                    variant_title,
                    # Version names can repeat across cases, so the checkbox names its case.
                    f"{case_node.title}, version {variant_title}",
                )
            )
        for node in touched:
            node.pairs = (*node.pairs, case.pair)
    return roots


def walk(nodes: Iterable[TreeNode]) -> Iterable[TreeNode]:
    for node in nodes:
        yield node
        yield from walk(node.children)


def tick_state(node: TreeNode, selected: Collection[Pair]) -> bool | None:
    """True when every case under `node` is selected, False when none is, None when some are."""
    ticked = sum(1 for pair in node.pairs if pair in selected)
    if ticked == 0:
        return False
    return True if ticked == len(node.pairs) else None


def set_ticked(selected: Collection[Pair], node: TreeNode, *, ticked: bool) -> set[Pair]:
    result = set(selected)
    if ticked:
        result.update(node.pairs)
    else:
        result.difference_update(node.pairs)
    return result


def ordered_selection(cases: Iterable[CaseRow], selected: Collection[Pair]) -> tuple[Pair, ...]:
    """The selected pairs that are current cases, in catalogue order."""
    return tuple(case.pair for case in cases if case.pair in selected)


@dataclass(frozen=True)
class PreRunSummary:
    environment: str
    case_count: int
    parallel_limit: int | None
    serial_keys: tuple[str, ...]
    problems: tuple[str, ...]
    screenshots_published: bool = False

    @property
    def blocked(self) -> bool:
        return bool(self.problems)


def _run_problem_text(problem: str, environment: str) -> str:
    reason, separator, details = problem.partition(": ")
    advice = {
        f"Missing secrets for {environment}": (
            f"Set the missing values for {environment} in .env or the environment"
        ),
        f"Apps with neither ui_url nor api_url in {environment}": (
            f"Add a website or API address (ui_url or api_url) in {environment} for these apps"
        ),
        f"{environment} is a production environment; cases not tagged read_only": (
            f"{environment} is a production environment. Choose another environment or remove "
            "these cases that lack the read_only tag"
        ),
    }
    if separator and reason in advice:
        return f"{advice[reason]}: {details}."
    return problem


def prerun_summary(
    project: Project,
    env_name: str,
    cases: Sequence[CaseRow],
    *,
    parallel_limit: int | None,
    environ: Mapping[str, str] = os.environ,
) -> PreRunSummary:
    """What a run of `cases` on `env_name` would be, and every problem that blocks it."""
    problems: list[str] = []
    if not cases:
        problems.append("Select at least one case before starting.")
    elif env_name not in project.environments:
        problems.append(f"Choose an available environment. {env_name} was not found.")
    else:
        low, high = parallel_limit_bounds()
        if parallel_limit is None or not low <= parallel_limit <= high:
            problems.append(f"Enter a whole number from {low} to {high} for Cases at once.")
        problems.extend(
            _run_problem_text(problem, env_name)
            for problem in blocking_problems(project, env_name, cases, environ)
        )
    return PreRunSummary(
        environment=env_name,
        case_count=len(cases),
        parallel_limit=parallel_limit,
        serial_keys=tuple(sorted({case.serial_key for case in cases if case.serial_key})),
        problems=tuple(problems),
        screenshots_published=project.settings.screenshots_on_failure
        and any(NO_SCREENSHOTS_TAG not in case.tags for case in cases),
    )
