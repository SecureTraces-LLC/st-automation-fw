from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from sta_fw.catalogue import CatalogueError
from sta_fw.config import AppEnvironment, EnvironmentConfig, Project, ProjectSettings
from sta_fw.dashboard.catalogue_store import (
    NO_RESULT,
    CaseFilter,
    CaseRow,
    build_tree,
    filter_cases,
    filter_options,
    load_cases_snapshot,
    ordered_selection,
    prerun_summary,
    read_current_cases,
    set_ticked,
    tick_state,
)
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker
from sta_fw.recorder import RunRecorder

_RUN_A = "20261216T101500Z_HOST_aaaaaa"
_RUN_B = "20261216T111500Z_HOST_bbbbbb"


def _row(
    case_id: str,
    variant_id: str = "",
    *,
    area: str = "sales",
    workflow: str = "orders",
    scenario: str = "checkout",
    tags: tuple[str, ...] = (),
    refs: tuple[tuple[str, str], ...] = (),
    apps: tuple[str, ...] = (),
    serial_key: str | None = None,
    last_result: str | None = None,
) -> CaseRow:
    return CaseRow(
        case_id=case_id,
        variant_id=variant_id,
        node_id=f"workflows/{area}/{workflow}/test_{scenario}.py::test_{case_id}",
        area=area,
        workflow=workflow,
        scenario=scenario,
        area_title=area.title(),
        workflow_title=workflow.title(),
        scenario_title=scenario.title(),
        case_title=f"Case {case_id}",
        tags=tags,
        refs=refs,
        apps=apps,
        serial_key=serial_key,
        serial_order=None,
        file=f"workflows/{area}/{workflow}/test_{scenario}.py",
        line=1,
        last_result=last_result,
    )


def _entry(
    case_id: str,
    variant_id: str = "",
    *,
    area: str = "sales",
    file: str = "workflows/sales/orders/test_checkout.py",
    tags: list[str] | None = None,
) -> CatalogueEntry:
    return CatalogueEntry(
        case_id=case_id,
        variant_id=variant_id,
        node_id=f"{file}::test_{case_id}",
        area=area,
        workflow="orders",
        area_title=area.title(),
        workflow_title="Orders",
        scenario_title="Checkout",
        case_title=f"Case {case_id}",
        tags=[] if tags is None else tags,
        refs=[("jira", "PROJ-1")],
        serial_key=None,
        serial_order=None,
        apps=["shop"],
        file=file,
        line=3,
    )


def _project(
    root: Path,
    environments: Mapping[str, EnvironmentConfig] | None = None,
) -> Project:
    envs = dict(environments) if environments is not None else {"qa": EnvironmentConfig()}
    return Project(
        root=root,
        settings=ProjectSettings(name="Demo"),
        environments=envs,
        apps=(),
    )


# Tree


def test_build_tree_groups_area_workflow_scenario_case_and_variants() -> None:
    cases = [
        _row("ORD-1"),
        _row("ORD-2", "small"),
        _row("ORD-2", "large"),
        _row("INV-1", area="billing", workflow="invoices", scenario="send"),
    ]

    tree = build_tree(cases)

    assert [node.title for node in tree] == ["Sales", "Billing"]
    sales = tree[0]
    assert sales.level == "area"
    assert sales.pairs == (("ORD-1", ""), ("ORD-2", "small"), ("ORD-2", "large"))
    workflow = sales.children[0]
    assert (workflow.level, workflow.title) == ("workflow", "Orders")
    scenario = workflow.children[0]
    assert (scenario.level, scenario.title) == ("scenario", "Checkout")
    plain, parametrized = scenario.children
    assert (plain.level, plain.title, plain.children) == ("case", "Case ORD-1 (ORD-1)", [])
    assert plain.pairs == (("ORD-1", ""),)
    assert parametrized.level == "case"
    assert [(v.level, v.title, v.pairs) for v in parametrized.children] == [
        ("variant", "small", (("ORD-2", "small"),)),
        ("variant", "large", (("ORD-2", "large"),)),
    ]
    keys = [sales.key, workflow.key, scenario.key, plain.key, parametrized.key]
    assert len(set(keys)) == len(keys)


def test_variant_names_say_whose_variant_it_is() -> None:
    cases = [
        _row("ORD-2", "small"),
        _row("ORD-2", "large"),
        _row("ORD-5", "small"),
    ]

    tree = build_tree(cases)

    scenario = tree[0].children[0].children[0]
    labels = [variant.label for case in scenario.children for variant in case.children]
    assert labels == [
        "Case ORD-2 (ORD-2), version small",
        "Case ORD-2 (ORD-2), version large",
        "Case ORD-5 (ORD-5), version small",
    ]
    assert scenario.children[0].children[0].title == "small"
    assert scenario.children[0].label == scenario.children[0].title


def test_build_tree_of_no_cases_is_empty() -> None:
    assert build_tree([]) == []


def test_tick_state_is_true_false_or_mixed() -> None:
    tree = build_tree([_row("ORD-1"), _row("ORD-2")])
    area = tree[0]

    assert tick_state(area, set()) is False
    assert tick_state(area, {("ORD-1", "")}) is None
    assert tick_state(area, {("ORD-1", ""), ("ORD-2", "")}) is True


def test_ticking_a_level_ticks_everything_under_it_and_unticking_clears_it() -> None:
    rows = [_row("ORD-1"), _row("ORD-2", "a"), _row("ORD-2", "b"), _row("X-1", area="x")]
    tree = build_tree(rows)
    sales = tree[0]

    selected = set_ticked({("X-1", "")}, sales, ticked=True)
    assert selected == {("X-1", ""), ("ORD-1", ""), ("ORD-2", "a"), ("ORD-2", "b")}

    variant_case = sales.children[0].children[0].children[1]
    selected = set_ticked(selected, variant_case, ticked=False)
    assert selected == {("X-1", ""), ("ORD-1", "")}


def test_ordered_selection_follows_catalogue_order_and_ignores_unknown_pairs() -> None:
    cases = [_row("ORD-1"), _row("ORD-2", "a"), _row("ORD-3")]

    pairs = ordered_selection(cases, {("ORD-3", ""), ("ORD-1", ""), ("GONE-1", "")})

    assert pairs == (("ORD-1", ""), ("ORD-3", ""))


# Filters


def test_tag_filter_keeps_cases_with_all_tags() -> None:
    cases = [
        _row("A-1", tags=("p1", "smoke")),
        _row("A-2", tags=("p1",)),
        _row("A-3", tags=("smoke", "p1", "slow")),
        _row("A-4", tags=("smoke",)),
    ]

    shown = filter_cases(cases, CaseFilter(tags=frozenset({"p1", "smoke"})))

    assert [case.case_id for case in shown] == ["A-1", "A-3"]


def test_empty_filter_keeps_every_case() -> None:
    cases = [_row("A-1"), _row("A-2")]

    assert filter_cases(cases, CaseFilter()) == cases


@pytest.mark.parametrize(
    ("ref_key", "ref_value", "expected"),
    [
        ("jira", "PROJ-1", ["A-1", "A-3"]),
        ("jira", None, ["A-1", "A-2", "A-3"]),
        ("jira", "PROJ-9", []),
        ("req", "R-1", ["A-2"]),
    ],
    ids=["key-and-value", "key-only", "no-match", "other-key"],
)
def test_reference_filter(ref_key: str, ref_value: str | None, expected: list[str]) -> None:
    cases = [
        _row("A-1", refs=(("jira", "PROJ-1"),)),
        _row("A-2", refs=(("jira", "PROJ-2"), ("req", "R-1"))),
        _row("A-3", refs=(("jira", "PROJ-1"), ("jira", "PROJ-3"))),
        _row("A-4"),
    ]

    shown = filter_cases(cases, CaseFilter(ref_key=ref_key, ref_value=ref_value))

    assert [case.case_id for case in shown] == expected


def test_app_and_last_result_filters_combine() -> None:
    cases = [
        _row("A-1", apps=("shop",), last_result="failed"),
        _row("A-2", apps=("shop",), last_result="passed"),
        _row("A-3", apps=("admin",), last_result="failed"),
        _row("A-4", apps=("shop",)),
    ]

    assert [c.case_id for c in filter_cases(cases, CaseFilter(app="shop"))] == [
        "A-1",
        "A-2",
        "A-4",
    ]
    assert [
        c.case_id for c in filter_cases(cases, CaseFilter(app="shop", last_result="failed"))
    ] == ["A-1"]
    assert [c.case_id for c in filter_cases(cases, CaseFilter(last_result=NO_RESULT))] == ["A-4"]


def test_filter_options_list_what_the_cases_have() -> None:
    cases = [
        _row("A-1", tags=("smoke", "p1"), refs=(("jira", "B-2"),), apps=("shop",)),
        _row("A-2", tags=("p1",), refs=(("jira", "A-1"), ("req", "R")), apps=("admin", "shop")),
    ]

    options = filter_options(cases)

    assert options.tags == ("p1", "smoke")
    assert options.references == {"jira": ("A-1", "B-2"), "req": ("R",)}
    assert options.apps == ("admin", "shop")


# Reading the catalogue and the last result


def _seed_result(
    db_path: Path, run_id: str, case_id: str, status: str, finished_at: str | None
) -> None:
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute(
            "INSERT INTO results (run_id, case_id, variant_id, status, finished_at, area, "
            "workflow, scenario, area_title, workflow_title, scenario_title, case_title) "
            "VALUES (?, ?, '', ?, ?, 'sales', 'orders', 'checkout', 'S', 'O', 'C', 'T')",
            (run_id, case_id, status, finished_at),
        )


def _upsert(db_path: Path, entries: Sequence[CatalogueEntry], *, remove: bool = False) -> None:
    RunRecorder(db_path, _RUN_A, db_path.parent, Masker([])).upsert_catalogue(
        entries, mark_missing_removed=remove
    )


def test_read_current_cases_skips_removed_and_reads_tags_refs_apps(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    _upsert(db_path, [_entry("ORD-1", tags=["smoke"]), _entry("ORD-2", "v1"), _entry("ORD-9")])
    _upsert(db_path, [_entry("ORD-1", tags=["smoke"]), _entry("ORD-2", "v1")], remove=True)

    cases = read_current_cases(db_path)

    assert [case.pair for case in cases] == [("ORD-1", ""), ("ORD-2", "v1")]
    first = cases[0]
    assert first.tags == ("smoke",)
    assert first.refs == (("jira", "PROJ-1"),)
    assert first.apps == ("shop",)
    assert first.scenario == "checkout"
    assert first.last_result is None


def test_last_result_is_the_latest_finished_result(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    _upsert(db_path, [_entry("ORD-1"), _entry("ORD-2"), _entry("ORD-3")])
    _seed_result(db_path, _RUN_A, "ORD-1", "failed", "2026-12-16T10:16:00.000000Z")
    _seed_result(db_path, _RUN_B, "ORD-1", "passed", "2026-12-16T11:16:00.000000Z")
    _seed_result(db_path, _RUN_A, "ORD-2", "error", "2026-12-16T10:17:00.000000Z")
    _seed_result(db_path, _RUN_B, "ORD-2", "not run", None)
    _seed_result(db_path, _RUN_B, "ORD-3", "not run", None)

    last = {case.case_id: case.last_result for case in read_current_cases(db_path)}

    assert last == {"ORD-1": "passed", "ORD-2": "error", "ORD-3": None}


def test_last_result_compares_instants_not_the_text_of_an_imported_timestamp(
    tmp_path: Path,
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    _upsert(db_path, [_entry("ORD-1"), _entry("ORD-2")])
    # As text, the basic form sorts after every extended-form stamp of the same year.
    _seed_result(db_path, _RUN_A, "ORD-1", "failed", "20261101T100000.000000Z")
    _seed_result(db_path, _RUN_B, "ORD-1", "passed", "2026-12-01T10:00:00.000000Z")
    _seed_result(db_path, _RUN_A, "ORD-2", "passed", "2026-11-01T10:00:00.000000Z")
    _seed_result(db_path, _RUN_B, "ORD-2", "failed", "20261201T100000.000000+00:00")

    last = {case.case_id: case.last_result for case in read_current_cases(db_path)}

    assert last == {"ORD-1": "passed", "ORD-2": "failed"}


def test_case_row_round_trips_to_a_catalogue_entry() -> None:
    row = _row("ORD-1", tags=("p1",), refs=(("jira", "X-1"),), apps=("shop",), serial_key="k")

    entry = row.to_entry()

    assert (entry.case_id, entry.variant_id, entry.area, entry.file) == (
        "ORD-1",
        "",
        "sales",
        "workflows/sales/orders/test_checkout.py",
    )
    assert entry.tags == ["p1"]
    assert entry.refs == [("jira", "X-1")]
    assert entry.serial_key == "k"


# Loading the snapshot (collection and upsert)


def _write_project(root: Path, *, suite: str | None = None) -> None:
    (root / "environments").mkdir(parents=True)
    (root / "automation.yaml").write_text("name: Demo Shop\n", encoding="utf-8")
    (root / "environments" / "qa.yaml").write_text("apps: {}\n", encoding="utf-8")
    if suite is not None:
        (root / "suites").mkdir()
        (root / "suites" / "smoke.yaml").write_text(suite, encoding="utf-8")


def _environ(tmp_path: Path) -> dict[str, str]:
    return {
        "STA_FW_WORK_FOLDER": str(tmp_path / "work"),
        "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output"),
    }


def test_snapshot_collects_upserts_and_marks_missing_removed(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root, suite="name: Smoke\ninclude:\n  - sales\n")
    environ = _environ(tmp_path)
    catalogues = [[_entry("ORD-1"), _entry("ORD-2")], [_entry("ORD-2")]]

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        return catalogues.pop(0)

    first = load_cases_snapshot(root, environ=environ, collector=collector)
    second = load_cases_snapshot(root, environ=environ, collector=collector)

    assert first.error is None
    assert first.title == "Demo Shop"
    assert [case.case_id for case in first.cases] == ["ORD-1", "ORD-2"]
    assert [case.case_id for case in second.cases] == ["ORD-2"]
    assert list(second.suites) == ["smoke"]
    assert second.suites_error is None


def test_refresh_after_a_failed_restore_creates_no_database(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root)
    environ = _environ(tmp_path)
    backups = tmp_path / "output" / "Demo-Shop" / "backups"
    backups.mkdir(parents=True)
    # A backup that cannot be read yet, such as a cloud file still downloading.
    (backups / "alice_PC.sqlite").write_bytes(b"not readable yet")

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        return [_entry("ORD-1")]

    snapshot = load_cases_snapshot(root, environ=environ, collector=collector)

    assert snapshot.error is not None
    assert "Database restore failed: No usable database backup" in snapshot.error
    assert snapshot.cases == ()
    assert not database_path(tmp_path / "work").exists()


def test_failed_collection_keeps_previous_catalogue_and_masks_the_error(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root)
    environ = _environ(tmp_path)
    calls: list[int] = []

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        calls.append(1)
        if len(calls) == 1:
            return [_entry("ORD-1")]
        raise CatalogueError(
            f"Collection failed with exit code 2:\n{project_root}/broken.py:3"
            "\n/opt/elsewhere/test_other.py:10\nC:\\external folder\\test_more.py:12"
        )

    load_cases_snapshot(root, environ=environ, collector=collector)
    snapshot = load_cases_snapshot(root, environ=environ, collector=collector)

    assert [case.case_id for case in snapshot.cases] == ["ORD-1"]
    assert snapshot.error is not None
    assert "broken.py:3" in snapshot.error
    assert "test_other.py:10" in snapshot.error
    assert "test_more.py:12" in snapshot.error
    assert "/opt/elsewhere" not in snapshot.error
    assert "external folder" not in snapshot.error
    assert str(root) not in snapshot.error
    assert str(tmp_path) not in snapshot.error


def test_variant_id_holding_a_secret_is_never_recorded(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root)
    (root / "environments" / "qa.yaml").write_text(
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [SHOP_TOKEN]\n",
        encoding="utf-8",
    )
    (root / "apps" / "shop").mkdir(parents=True)
    environ = {**_environ(tmp_path), "SHOP_TOKEN": "tok-12345678"}
    catalogues = [
        [_entry("ORD-1")],
        [_entry("ORD-1"), _entry("ORD-2", "user-tok-12345678"), _entry("ORD-3", "x")],
    ]

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        return catalogues.pop(0)

    load_cases_snapshot(root, environ=environ, collector=collector)
    snapshot = load_cases_snapshot(root, environ=environ, collector=collector)

    assert [case.pair for case in snapshot.cases] == [("ORD-1", "")]
    assert snapshot.error is not None
    assert snapshot.error.endswith("ids= that holds no secret: ORD-2")
    assert "tok-12345678" not in snapshot.error
    with contextlib.closing(connect_database(database_path(tmp_path / "work"))) as conn:
        stored = [str(row[0]) for row in conn.execute("SELECT variant_id FROM cases")]
    assert stored == [""]


def test_snapshot_with_bad_configuration_reports_it(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "automation.yaml").write_text("name: X\nunknown: 1\n", encoding="utf-8")

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        raise AssertionError("must not collect")

    snapshot = load_cases_snapshot(root, environ=_environ(tmp_path), collector=collector)

    assert snapshot.project is None
    assert snapshot.cases == ()
    assert snapshot.error is not None
    assert "automation.yaml" in snapshot.error


def test_snapshot_with_bad_suite_still_shows_cases(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root, suite="name: Smoke\ninclude: []\n")

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        return [_entry("ORD-1")]

    snapshot = load_cases_snapshot(root, environ=_environ(tmp_path), collector=collector)

    assert [case.case_id for case in snapshot.cases] == ["ORD-1"]
    assert snapshot.suites == {}
    assert snapshot.suites_error is not None
    assert "suites/smoke.yaml" in snapshot.suites_error


def test_snapshot_refuses_a_work_folder_inside_the_project(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _write_project(root)
    environ = {
        "STA_FW_WORK_FOLDER": str(root / "work"),
        "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output"),
    }

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        raise AssertionError("must not collect")

    snapshot = load_cases_snapshot(root, environ=environ, collector=collector)

    assert snapshot.error is not None
    assert "inside the project folder" in snapshot.error
    assert not (root / "work").exists()


# Pre-run summary


def _env(
    *,
    production: bool = False,
    apps: Mapping[str, AppEnvironment] | None = None,
) -> EnvironmentConfig:
    return EnvironmentConfig(production=production, apps=dict(apps or {}))


def test_prerun_summary_without_problems(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        {"qa": _env(apps={"shop": AppEnvironment(ui_url="https://shop.example")})},
    )
    cases = [
        _row("A-1", apps=("shop",), serial_key="cart"),
        _row("A-2", serial_key="cart"),
        _row("A-3", serial_key="admin"),
        _row("A-4"),
    ]

    summary = prerun_summary(project, "qa", cases, parallel_limit=2, environ={})

    assert summary.environment == "qa"
    assert summary.case_count == 4
    assert summary.parallel_limit == 2
    assert summary.serial_keys == ("admin", "cart")
    assert summary.problems == ()
    assert summary.blocked is False


@pytest.mark.parametrize(
    ("screenshots_on_failure", "tags", "published"),
    [
        (True, [(), ("no_screenshots",)], True),
        (True, [("no_screenshots",), ("no_screenshots",)], False),
        (False, [(), ()], False),
    ],
    ids=["some-case-takes-screenshots", "every-case-opts-out", "screenshots-off"],
)
def test_prerun_summary_says_when_failure_screenshots_are_published(
    tmp_path: Path,
    screenshots_on_failure: bool,
    tags: list[tuple[str, ...]],
    published: bool,
) -> None:
    project = Project(
        root=tmp_path,
        settings=ProjectSettings(name="Demo", screenshots_on_failure=screenshots_on_failure),
        environments={"qa": EnvironmentConfig()},
        apps=(),
    )
    cases = [_row(f"A-{index}", tags=case_tags) for index, case_tags in enumerate(tags, 1)]

    summary = prerun_summary(project, "qa", cases, parallel_limit=1, environ={})

    assert summary.screenshots_published is published


def test_prerun_summary_lists_missing_secret_names_only(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        {
            "qa": _env(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://shop.example", secrets=("SHOP_SET", "SHOP_MISSING")
                    )
                }
            )
        },
    )

    summary = prerun_summary(
        project, "qa", [_row("A-1")], parallel_limit=1, environ={"SHOP_SET": "value-1234"}
    )

    assert summary.problems == (
        "Set the missing values for qa in .env or the environment: SHOP_MISSING.",
    )
    assert "value-1234" not in " ".join(summary.problems)
    assert summary.blocked is True


def test_prerun_summary_flags_used_app_without_any_address(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        {
            "qa": _env(
                apps={
                    "shop": AppEnvironment(),
                    "admin": AppEnvironment(api_url="https://admin.example"),
                    "unused": AppEnvironment(),
                }
            )
        },
    )
    cases = [_row("A-1", apps=("shop", "admin")), _row("A-2", apps=("ghost",))]

    summary = prerun_summary(project, "qa", cases, parallel_limit=1, environ={})

    assert summary.problems == (
        "Add a website or API address (ui_url or api_url) in qa for these apps: ghost, shop.",
    )


def test_prerun_summary_lists_cases_not_read_only_on_production(tmp_path: Path) -> None:
    project = _project(tmp_path, {"prod": _env(production=True)})
    cases = [
        _row("A-1", tags=("read_only",)),
        _row("A-2", "x"),
        _row("A-2", "y"),
        _row("A-3", tags=("smoke",)),
    ]

    summary = prerun_summary(project, "prod", cases, parallel_limit=1, environ={})

    assert summary.problems == (
        "prod is a production environment. Choose another environment or remove "
        "these cases that lack the read_only tag: A-2, A-3.",
    )


@pytest.mark.parametrize(
    ("limit", "problem"),
    [
        (None, "Enter a whole number from 1 to 32 for Cases at once."),
        (0, "Enter a whole number from 1 to 32 for Cases at once."),
        (33, "Enter a whole number from 1 to 32 for Cases at once."),
    ],
    ids=["not-a-number", "too-low", "too-high"],
)
def test_prerun_summary_refuses_parallel_limit_out_of_range(
    tmp_path: Path, limit: int | None, problem: str
) -> None:
    project = _project(tmp_path)

    summary = prerun_summary(project, "qa", [_row("A-1")], parallel_limit=limit, environ={})

    assert summary.problems == (problem,)


def test_prerun_summary_with_no_cases_and_unknown_environment(tmp_path: Path) -> None:
    project = _project(tmp_path)

    empty = prerun_summary(project, "qa", [], parallel_limit=1, environ={})
    unknown = prerun_summary(project, "nope", [_row("A-1")], parallel_limit=1, environ={})

    assert empty.problems == ("Select at least one case before starting.",)
    assert unknown.problems == ("Choose an available environment. nope was not found.",)


def test_prerun_summary_reports_unreadable_dotenv(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        {"qa": _env(apps={"shop": AppEnvironment(ui_url="https://s.example", secrets=("TOK",))})},
    )
    (tmp_path / ".env").write_bytes(b"TOK=\xff\xfe\n")

    summary = prerun_summary(project, "qa", [_row("A-1")], parallel_limit=1, environ={})

    assert summary.problems == (".env: not UTF-8 text (save it as UTF-8)",)


def test_suites_match_fresh_refs_and_mask_unmatched_values(tmp_path: Path) -> None:
    root = tmp_path / "project"
    token, missing = "synthetic-existing-token", "synthetic-missing-token"
    _write_project(root, suite=f"name: Smoke\ninclude:\n  - ref: {{jira: {token}}}\n")
    (root / "apps/shop").mkdir(parents=True)
    (root / "automation.yaml").write_text(
        "name: Demo Shop\nreferences: {jira: Jira}\n", encoding="utf-8"
    )
    (root / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [TOKEN, OTHER_TOKEN]\n",
        encoding="utf-8",
    )
    (root / "suites/missing.yaml").write_text(
        f"name: Missing\ninclude:\n  - ref: {{jira: {missing}}}\n", encoding="utf-8"
    )
    (root / ".env").write_text(f"TOKEN={token}\nOTHER_TOKEN={missing}\n", encoding="utf-8")

    def collector(project_root: Path, *, environ: Mapping[str, str]) -> list[CatalogueEntry]:
        return [_entry("ORD-1").model_copy(update={"refs": [("jira", token)]})]

    snapshot = load_cases_snapshot(root, environ=_environ(tmp_path), collector=collector)
    assert snapshot.cases[0].refs == (("jira", "****"),)
    assert snapshot.suite_selections["smoke"] == (("ORD-1", ""),)
    error = snapshot.suite_selections["missing"]
    assert isinstance(error, str)
    assert "jira" in error
    assert "****" in error
    assert missing not in error
