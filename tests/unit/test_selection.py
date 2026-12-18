from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from sta_fw import selection, selection_plugin
from sta_fw.config import BrowserMode, ConfigError, Project, load_project
from sta_fw.markers import CatalogueEntry
from sta_fw.selection import (
    MAX_SELECTION_BYTES,
    CaseEntry,
    PathEntry,
    RefEntry,
    SelectionError,
    Suite,
    SuiteError,
    TagEntry,
    apply_selection,
    load_suites,
    read_selection,
    resolve_suite,
    write_selection,
)

_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "  p1: Priority 1\n"
    "  slow: Slow cases\n"
    "references:\n"
    "  jira: Jira ticket\n"
    "  requirement: Requirement id\n"
)


def _make_project(root: Path, suites: dict[str, str] | None = None) -> Project:
    root.mkdir(parents=True, exist_ok=True)
    (root / "automation.yaml").write_text(_AUTOMATION_YAML, encoding="utf-8")
    (root / "apps" / "shop").mkdir(parents=True, exist_ok=True)
    envs = root / "environments"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://qa.shop.example.com\n",
        encoding="utf-8",
    )
    if suites is not None:
        suites_dir = root / "suites"
        suites_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in suites.items():
            (suites_dir / filename).write_text(content, encoding="utf-8")
    return load_project(root)


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")


def _entry(
    *,
    case_id: str,
    variant_id: str = "",
    area: str = "sales",
    workflow: str = "order_to_delivery",
    scenario: str = "order_status",
    tags: list[str] | None = None,
    refs: list[tuple[str, str]] | None = None,
) -> CatalogueEntry:
    file = f"workflows/{area}/{workflow}/test_{scenario}.py"
    suffix = f"[{variant_id}]" if variant_id else ""
    return CatalogueEntry(
        case_id=case_id,
        variant_id=variant_id,
        node_id=f"{file}::test_{case_id.lower().replace('-', '_')}{suffix}",
        area=area,
        workflow=workflow,
        area_title=area.title(),
        workflow_title=workflow.replace("_", " ").title(),
        scenario_title=scenario.replace("_", " ").title(),
        case_title=f"Case {case_id}",
        tags=list(tags) if tags is not None else [],
        refs=list(refs) if refs is not None else [],
        serial_key=None,
        serial_order=None,
        apps=["shop"],
        file=file,
        line=1,
    )


def _sample_catalogue() -> list[CatalogueEntry]:
    return [
        _entry(
            case_id="ORD-001",
            variant_id="card",
            area="sales",
            workflow="order_to_delivery",
            scenario="order_status",
            tags=["smoke"],
            refs=[("jira", "PROJ-100")],
        ),
        _entry(
            case_id="ORD-001",
            variant_id="wallet",
            area="sales",
            workflow="order_to_delivery",
            scenario="order_status",
            tags=["smoke"],
            refs=[("jira", "PROJ-100")],
        ),
        _entry(
            case_id="ORD-002",
            area="sales",
            workflow="order_to_delivery",
            scenario="cancelled_order",
            tags=["slow"],
        ),
        _entry(
            case_id="ORD-014",
            area="sales",
            workflow="returns",
            scenario="return_label",
            tags=["p1"],
        ),
        _entry(
            case_id="FIN-001",
            area="finance",
            workflow="refunds",
            scenario="refund_ledger",
            tags=["p1"],
            refs=[("jira", "PROJ-123")],
        ),
        _entry(
            case_id="FIN-002",
            area="finance",
            workflow="invoicing",
            scenario="invoice_pdf",
            tags=["slow"],
            refs=[("requirement", "REQ-7")],
        ),
        _entry(
            case_id="WMS-001",
            area="warehouse",
            workflow="dispatch",
            scenario="packing_slip",
        ),
    ]


@pytest.mark.parametrize(
    ("path_entry", "expected"),
    [
        (
            "sales",
            [
                ("ORD-001", "card"),
                ("ORD-001", "wallet"),
                ("ORD-002", ""),
                ("ORD-014", ""),
            ],
        ),
        (
            "sales/order_to_delivery",
            [
                ("ORD-001", "card"),
                ("ORD-001", "wallet"),
                ("ORD-002", ""),
            ],
        ),
        (
            "sales/order_to_delivery/cancelled_order",
            [("ORD-002", "")],
        ),
    ],
    ids=["area-level", "workflow-level", "scenario-level"],
)
def test_resolve_suite_matches_path_levels(
    path_entry: str, expected: list[tuple[str, str]]
) -> None:
    suite = Suite(name="Path check", include=[PathEntry(path=path_entry)])

    assert resolve_suite(suite, _sample_catalogue()) == expected


def test_resolve_suite_mixes_all_entry_kinds_in_catalogue_order_with_exclude() -> None:
    suite = Suite.model_validate(
        {
            "name": "Client sign-off",
            "include": [
                {"ref": {"requirement": "REQ-7"}},
                {"tag": "p1"},
                {"case": "ORD-001"},
                "warehouse",
                "sales/order_to_delivery",
                "finance/refunds/refund_ledger",
            ],
            "exclude": [
                {"tag": "slow"},
            ],
        }
    )

    result = resolve_suite(suite, _sample_catalogue())

    assert result == [
        ("ORD-001", "card"),
        ("ORD-001", "wallet"),
        ("ORD-014", ""),
        ("FIN-001", ""),
        ("WMS-001", ""),
    ]


def test_resolve_suite_matches_digit_prefixed_scenario_path() -> None:
    catalogue = [
        _entry(
            case_id="ORD-010",
            area="sales",
            workflow="orders",
            scenario="3ds",
        ),
        _entry(
            case_id="ORD-011",
            area="sales",
            workflow="orders",
            scenario="checkout",
        ),
    ]
    suite = Suite.model_validate({"name": "3DS flow", "include": ["sales/orders/3ds"]})

    assert resolve_suite(suite, catalogue) == [("ORD-010", "")]


def test_resolve_suite_excludes_multiple_entries_of_every_kind() -> None:
    suite = Suite.model_validate(
        {
            "name": "Broad minus all kinds",
            "include": ["sales", "finance", "warehouse"],
            "exclude": [
                "sales/returns",
                {"case": "ORD-002"},
                {"tag": "slow"},
                {"ref": {"jira": "PROJ-123"}},
            ],
        }
    )

    assert resolve_suite(suite, _sample_catalogue()) == [
        ("ORD-001", "card"),
        ("ORD-001", "wallet"),
        ("WMS-001", ""),
    ]


def test_resolve_suite_case_id_selects_all_parametrized_variants() -> None:
    suite = Suite(name="Variants", include=[CaseEntry(case="ORD-001")])

    assert resolve_suite(suite, _sample_catalogue()) == [
        ("ORD-001", "card"),
        ("ORD-001", "wallet"),
    ]


def test_resolve_suite_lists_unmatched_include_and_exclude_in_one_error() -> None:
    suite = Suite(
        name="Broken suite",
        include=[
            PathEntry(path="sales/missing_workflow"),
            CaseEntry(case="ORD-001"),
            RefEntry(key="jira", value="PROJ-999"),
        ],
        exclude=[
            TagEntry(tag="read_only"),
            CaseEntry(case="ORD-999"),
        ],
    )

    with pytest.raises(SuiteError) as exc_info:
        resolve_suite(suite, _sample_catalogue())

    message = str(exc_info.value)
    assert "sales/missing_workflow" in message
    assert "ref: {jira: PROJ-999}" in message
    assert "tag: read_only" in message
    assert "case: ORD-999" in message
    assert "ORD-001" not in message


def test_resolve_suite_empty_after_exclude_raises_suite_error() -> None:
    suite = Suite(
        name="Empty after exclude",
        include=[PathEntry(path="sales/order_to_delivery/cancelled_order")],
        exclude=[TagEntry(tag="slow")],
    )

    with pytest.raises(SuiteError, match="Empty after exclude"):
        resolve_suite(suite, _sample_catalogue())


def test_load_suites_without_folder_or_files_returns_empty_dict(tmp_path: Path) -> None:
    project_no_dir = _make_project(tmp_path / "no_dir")
    assert load_suites(project_no_dir) == {}

    project_empty_dir = _make_project(tmp_path / "empty_dir", suites={})
    assert load_suites(project_empty_dir) == {}


def test_load_suites_loads_valid_yaml_ignores_uppercase_suffix_and_allows_reserved_tags(
    tmp_path: Path,
) -> None:
    project = _make_project(
        tmp_path,
        suites={
            "client_signoff.yaml": (
                "name: '  Client sign-off  '\n"
                "include:\n"
                "  - sales/order_to_delivery\n"
                "  - case: ORD-014\n"
                "  - tag: p1\n"
                "  - tag: read_only\n"
                "  - ref: {jira: PROJ-123}\n"
                "exclude:\n"
                "  - tag: slow\n"
            ),
            "ignored.YAML": "name: Ignored\ninclude:\n  - sales\n",
        },
    )

    suites = load_suites(project)

    assert list(suites) == ["client_signoff"]
    suite = suites["client_signoff"]
    assert suite.name == "Client sign-off"
    assert suite.include == [
        PathEntry(path="sales/order_to_delivery"),
        CaseEntry(case="ORD-014"),
        TagEntry(tag="p1"),
        TagEntry(tag="read_only"),
        RefEntry(key="jira", value="PROJ-123"),
    ]
    assert suite.exclude == [TagEntry(tag="slow")]
    assert suite.browser_mode is None

    with pytest.raises(ValidationError):
        suite.name = "Changed"


@pytest.mark.parametrize("mode", ["clean", "sign_in_profile", "my_browser"])
def test_load_suites_parses_browser_mode(tmp_path: Path, mode: BrowserMode) -> None:
    project = _make_project(
        tmp_path,
        suites={
            "signoff.yaml": f"name: Sign-off\nbrowser_mode: {mode}\ninclude:\n  - sales\n",
        },
    )

    suites = load_suites(project)

    assert suites["signoff"].browser_mode == mode


@pytest.mark.parametrize(
    "raw_mode",
    ["unknown_mode", "123", "true"],
    ids=["unknown-string", "integer", "boolean"],
)
def test_load_suites_refuses_invalid_browser_mode(tmp_path: Path, raw_mode: str) -> None:
    project = _make_project(
        tmp_path,
        suites={
            "bad_mode.yaml": f"name: Bad\nbrowser_mode: {raw_mode}\ninclude:\n  - sales\n",
        },
    )

    with pytest.raises(ConfigError) as exc_info:
        load_suites(project)

    message = str(exc_info.value)
    assert "suites/bad_mode.yaml" in message
    assert "browser_mode" in message
    assert raw_mode not in message


@pytest.mark.parametrize(
    "bad_path",
    [
        "../x",
        "/etc",
        "sales/../x",
        "Sales",
        "sales/orders/a-b",
        f"sales/orders/{'a' * 101}",
        "sales/orders/scenario/extra",
        "sales/",
        "",
    ],
    ids=[
        "parent-traversal",
        "absolute-path",
        "mid-traversal",
        "uppercase-area",
        "scenario-with-hyphen",
        "scenario-over-100-chars",
        "four-segments",
        "trailing-slash",
        "empty-path",
    ],
)
def test_load_suites_refuses_invalid_path_entries(tmp_path: Path, bad_path: str) -> None:
    project = _make_project(
        tmp_path,
        suites={"bad_path.yaml": f"name: Bad\ninclude:\n  - {json.dumps(bad_path)}\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_suites(project)

    message = str(exc_info.value)
    assert "suites/bad_path.yaml" in message
    assert "include.0" in message


@pytest.mark.parametrize(
    ("section", "entries_yaml", "expected_loc"),
    [
        (
            "include",
            "  - sales\n  - {case: ORD-001, tag: p1}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {area: sales}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {tag: not_allowed}\n",
            "include.1",
        ),
        (
            "exclude",
            "  - {tag: not_allowed}\n",
            "exclude.0",
        ),
        (
            "include",
            "  - sales\n  - {ref: {ticket: T-1}}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {ref: {jira: PROJ-1, requirement: REQ-1}}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {ref: {jira: [PROJ-1, PROJ-2]}}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {ref: {}}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - {case: bad_id}\n",
            "include.1",
        ),
        (
            "include",
            "  - sales\n  - 123\n",
            "include.1",
        ),
    ],
    ids=[
        "two-keys",
        "unknown-key",
        "unknown-tag-include",
        "unknown-tag-exclude",
        "unknown-ref-key",
        "ref-two-keys",
        "ref-list-value",
        "ref-empty-mapping",
        "bad-case-id",
        "non-string-non-mapping",
    ],
)
def test_load_suites_refuses_bad_entries_naming_file_and_index(
    tmp_path: Path,
    section: str,
    entries_yaml: str,
    expected_loc: str,
) -> None:
    yaml_text = (
        f"name: Bad\ninclude:\n{entries_yaml}"
        if section == "include"
        else f"name: Bad\ninclude:\n  - sales\nexclude:\n{entries_yaml}"
    )
    project = _make_project(tmp_path, suites={"signoff.yaml": yaml_text})

    with pytest.raises(ConfigError) as exc_info:
        load_suites(project)

    message = str(exc_info.value)
    assert "suites/signoff.yaml" in message
    assert expected_loc in message


@pytest.mark.parametrize(
    ("filename", "yaml_text"),
    [
        (
            "dup_top.yaml",
            "name: First\ninclude:\n  - sales\nname: Second\n",
        ),
        (
            "dup_nested.yaml",
            "name: Nested\ninclude:\n  - ref: {jira: PROJ-1, jira: PROJ-2}\n",
        ),
    ],
    ids=["top-level-duplicate", "nested-ref-duplicate"],
)
def test_load_suites_refuses_duplicate_yaml_keys(
    tmp_path: Path, filename: str, yaml_text: str
) -> None:
    project = _make_project(tmp_path, suites={filename: yaml_text})

    with pytest.raises(ConfigError) as exc_info:
        load_suites(project)

    message = str(exc_info.value)
    assert f"suites/{filename}" in message
    assert "a key is given twice" in message


@pytest.mark.parametrize(
    ("filename", "yaml_text"),
    [
        ("BadStem.yaml", "name: Valid\ninclude:\n  - sales\n"),
        ("empty_inc.yaml", "name: Valid\ninclude: []\n"),
        ("extra_key.yaml", "name: Valid\ninclude:\n  - sales\nunknown: 1\n"),
        ("blank_name.yaml", "name: '   '\ninclude:\n  - sales\n"),
        ("multiline_name.yaml", 'name: "Line 1\\nLine 2"\ninclude:\n  - sales\n'),
        ("long_name.yaml", f"name: {'a' * 101}\ninclude:\n  - sales\n"),
        ("padded_name.yaml", f"name: '{' ' * 500}ok'\ninclude:\n  - sales\n"),
    ],
    ids=[
        "bad-file-stem",
        "empty-include",
        "extra-top-level-key",
        "blank-name",
        "multiline-name",
        "name-over-100-chars",
        "padded-name-over-100-chars",
    ],
)
def test_load_suites_refuses_invalid_suite_metadata(
    tmp_path: Path, filename: str, yaml_text: str
) -> None:
    project = _make_project(tmp_path, suites={filename: yaml_text})

    with pytest.raises(ConfigError, match=re.escape(f"suites/{filename}")):
        load_suites(project)


def test_load_suites_yaml_error_does_not_echo_sentinel_value(tmp_path: Path) -> None:
    sentinel = "SUPER_SECRET_SUITE_SENTINEL_XYZ"
    project = _make_project(
        tmp_path,
        suites={"broken.yaml": f"name: Demo\nbroken: [unclosed {sentinel}\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_suites(project)

    message = str(exc_info.value)
    assert message.startswith("suites/broken.yaml, line ")
    assert message.endswith(": not valid YAML")
    assert sentinel not in message


def test_load_suites_refuses_symlinked_suite_file_pointing_outside(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: Outside\ninclude:\n  - sales\n", encoding="utf-8")
    project = _make_project(tmp_path / "project", suites={})
    _symlink_or_skip(project.root / "suites" / "escape.yaml", outside)

    with pytest.raises(ConfigError, match=r"suites/escape\.yaml"):
        load_suites(project)


def test_load_suites_refuses_broken_symlinked_suite_file(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", suites={})
    _symlink_or_skip(project.root / "suites" / "broken.yaml", tmp_path / "nonexistent.yaml")

    with pytest.raises(ConfigError, match=r"suites/broken\.yaml"):
        load_suites(project)


def test_load_suites_refuses_symlinked_suites_folder_pointing_outside(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside_suites"
    outside_dir.mkdir()
    (outside_dir / "signoff.yaml").write_text(
        "name: Outside\ninclude:\n  - sales\n",
        encoding="utf-8",
    )
    project = _make_project(tmp_path / "project")
    _symlink_or_skip(project.root / "suites", outside_dir, target_is_directory=True)

    with pytest.raises(ConfigError, match=r"^suites:"):
        load_suites(project)


def test_selection_file_round_trip(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "selection.json"
    pairs = [("ORD-001", "card"), ("ORD-001", "wallet"), ("FIN-001", "")]

    write_selection(target, pairs)

    raw = json.loads(target.read_text(encoding="utf-8"))
    assert raw == [
        {"case_id": "ORD-001", "variant_id": "card"},
        {"case_id": "ORD-001", "variant_id": "wallet"},
        {"case_id": "FIN-001", "variant_id": ""},
    ]
    assert read_selection(target) == pairs
    assert [p.name for p in target.parent.iterdir()] == ["selection.json"]


def test_read_selection_refuses_file_over_5mb_without_leaking_text(tmp_path: Path) -> None:
    target = tmp_path / "huge.json"
    sentinel = "SENTINEL_HUGE_SELECTION_XYZ"
    padding = " " * (MAX_SELECTION_BYTES - len(sentinel) + 1)
    target.write_text(sentinel + padding, encoding="utf-8")

    with pytest.raises(SelectionError) as exc_info:
        read_selection(target)

    message = str(exc_info.value)
    assert "size limit" in message
    assert sentinel not in message


def test_read_selection_refuses_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SelectionError, match="not found"):
        read_selection(tmp_path / "missing.json")


def test_read_selection_refuses_directory_and_non_utf8_bytes(tmp_path: Path) -> None:
    with pytest.raises(SelectionError, match="not a file"):
        read_selection(tmp_path)

    bad_utf8 = tmp_path / "non_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x80")
    with pytest.raises(SelectionError, match="not valid UTF-8"):
        read_selection(bad_utf8)


@pytest.mark.parametrize(
    ("bad_pairs", "expected_fragment"),
    [
        ([], "must not be empty"),
        ([("ORD-001", ""), ("ORD-001", "")], "duplicate"),
        ([("bad_id", "")], "invalid case_id"),
    ],
    ids=["empty", "duplicate-pair", "invalid-case-id"],
)
def test_write_selection_refuses_invalid_pairs_without_creating_file(
    tmp_path: Path,
    bad_pairs: list[tuple[str, str]],
    expected_fragment: str,
) -> None:
    target = tmp_path / "selection.json"

    with pytest.raises(SelectionError, match=expected_fragment):
        write_selection(target, bad_pairs)

    assert not target.exists()


def test_write_selection_refuses_payload_over_limit_without_replacing_existing_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "selection.json"
    write_selection(target, [("ORD-001", "card")])
    original_bytes = target.read_bytes()

    with pytest.raises(SelectionError, match="size limit"):
        write_selection(target, [("ORD-001", "x" * MAX_SELECTION_BYTES)])

    assert target.read_bytes() == original_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["selection.json"]


@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        ("{not valid json SENTINEL_SEL", "not valid JSON"),
        ("9" * 5000, "not valid JSON"),
        ("[" * 200_000 + "]" * 200_000, "not valid JSON"),
        ('{"case_id": "ORD-1", "variant_id": "SENTINEL_SEL"}', "JSON list"),
        ('"SENTINEL_SEL"', "JSON list"),
        ("[]", "must not be empty"),
        ('["SENTINEL_SEL"]', "'case_id' and 'variant_id'"),
        ('[{"case_id": "ORD-1"}]', "'case_id' and 'variant_id'"),
        (
            '[{"case_id": "ORD-1", "variant_id": "", "extra": "SENTINEL_SEL"}]',
            "'case_id' and 'variant_id'",
        ),
        ('[{"case_id": 123, "variant_id": ""}]', "'case_id' and 'variant_id'"),
        ('[{"case_id": "ORD-1", "variant_id": null}]', "'case_id' and 'variant_id'"),
        (
            '[{"case_id": "ORD-1", "case_id": "ORD-2", "variant_id": "SENTINEL_SEL"}]',
            "duplicate JSON key",
        ),
        ('[{"case_id": "bad-id-SENTINEL_SEL", "variant_id": ""}]', "invalid case_id"),
        ('[{"case_id": "ORD1", "variant_id": ""}]', "invalid case_id"),
        (
            '[{"case_id": "ORD-1", "variant_id": "SENTINEL_SEL"}, '
            '{"case_id": "ORD-1", "variant_id": "SENTINEL_SEL"}]',
            "duplicate",
        ),
    ],
    ids=[
        "invalid-json",
        "5000-digit-integer",
        "deeply-nested-brackets",
        "top-level-object",
        "top-level-string",
        "empty-list",
        "item-not-object",
        "missing-variant-id",
        "extra-field",
        "case-id-not-string",
        "variant-id-null",
        "duplicate-json-key",
        "bad-case-id-lowercase",
        "bad-case-id-no-hyphen",
        "duplicate-pair",
    ],
)
def test_read_selection_refuses_bad_files_with_fixed_message(
    tmp_path: Path,
    content: str,
    expected_fragment: str,
) -> None:
    target = tmp_path / "selection.json"
    target.write_text(content, encoding="utf-8")

    with pytest.raises(SelectionError) as exc_info:
        read_selection(target)

    message = str(exc_info.value)
    assert expected_fragment in message
    assert "SENTINEL_SEL" not in message


def test_apply_selection_refuses_missing_and_ambiguous_pairs() -> None:
    entries = [
        _entry(case_id="ORD-001", variant_id="dup"),
        _entry(case_id="ORD-001", variant_id="dup"),
        _entry(case_id="FIN-001", variant_id=""),
    ]
    items = ["a", "b", "c"]

    with pytest.raises(SelectionError) as exc_info:
        apply_selection(items, entries, [("ORD-001", "dup"), ("ORD-999", "")])

    message = str(exc_info.value)
    assert "ORD-999" in message
    assert "ORD-001[dup]" in message
    assert items == ["a", "b", "c"]


@pytest.mark.parametrize(
    ("bad_pairs", "expected_fragment"),
    [
        ([], "must not be empty"),
        ([("FIN-001", ""), ("FIN-001", "")], "duplicate"),
        ([("bad_id", "")], "invalid case_id"),
    ],
    ids=["empty", "duplicate-pair", "invalid-case-id"],
)
def test_apply_selection_validates_pairs(
    bad_pairs: list[tuple[str, str]],
    expected_fragment: str,
) -> None:
    entries = [_entry(case_id="FIN-001")]
    items = ["a"]

    with pytest.raises(SelectionError, match=expected_fragment):
        apply_selection(items, entries, bad_pairs)

    assert items == ["a"]


@pytest.mark.parametrize(
    ("variant_id", "should_show"),
    [
        ("v" * 100, True),
        ("v" * 101, False),
        ("bad\nSENTINEL_VAR", False),
        ("bad\rSENTINEL_VAR", False),
        ("bad\tSENTINEL_VAR", False),
        ("bad\x1bSENTINEL_VAR", False),
    ],
    ids=[
        "max-100-printable-shown",
        "101-chars-hidden",
        "newline-hidden",
        "carriage-return-hidden",
        "tab-hidden",
        "escape-hidden",
    ],
)
def test_apply_selection_redacts_unsafe_variant_id_in_error(
    variant_id: str,
    should_show: bool,
) -> None:
    entries = [_entry(case_id="FIN-001")]
    items = ["a"]

    with pytest.raises(SelectionError) as exc_info:
        apply_selection(items, entries, [("ORD-999", variant_id)])

    message = str(exc_info.value)
    assert "ORD-999" in message
    if should_show:
        assert f"ORD-999[{variant_id}]" in message
        assert "(variant id not shown)" not in message
    else:
        assert "ORD-999 (variant id not shown)" in message
        assert variant_id not in message
        assert "SENTINEL_VAR" not in message


def test_selection_module_is_pytest_free_and_plugin_owns_wiring() -> None:
    tree = ast.parse(inspect.getsource(selection))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".", 1)[0])

    assert "pytest" not in imported
    assert not hasattr(selection, "apply_selection_option")
    assert callable(selection_plugin.add_selection_options)
    assert callable(selection_plugin.configure_selection)
    assert callable(selection_plugin.check_selection_collection_errors)
    assert callable(selection_plugin.apply_selection_option)
