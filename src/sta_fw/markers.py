"""Marker validation, hierarchy titles, catalogue entries and deterministic sort."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path, PurePosixPath

import pytest
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from sta_fw.config import (
    FRAMEWORK_MARKERS,
    PYTEST_BUILTIN_MARKERS,
    Project,
    validate_plain_name,
    validate_single_line_text,
)

_CASE_ID_RE = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+")
_SCENARIO_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
_MAX_CASE_ID_LEN = 32
_MAX_SCENARIO_NAME_LEN = 100
_MAX_REF_VALUE_LEN = 100
MAX_CATALOGUE_TITLE_LEN = 200
_TIMEOUT_MARKER_PROBLEM = (
    "timeout marker takes exactly one positional number of seconds greater than zero"
)

type SortKey = tuple[int, int, str, int, int]

SORT_KEY: pytest.StashKey[SortKey] = pytest.StashKey()
_FALLBACK_SORT_KEY: SortKey = (2, 0, "", 0, 0)


class CatalogueEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    variant_id: str
    node_id: str
    area: str
    workflow: str
    area_title: str
    workflow_title: str
    scenario_title: str
    case_title: str
    tags: list[str]
    refs: list[tuple[str, str]]
    serial_key: str | None
    serial_order: StrictInt | None = Field(default=None, ge=1)
    apps: list[str]
    file: str
    line: StrictInt = Field(ge=1)


CATALOGUE_ENTRY_KEY: pytest.StashKey[CatalogueEntry] = pytest.StashKey()


def register_markers(config: pytest.Config, project: Project) -> None:
    config.addinivalue_line("markers", "case_id(id): Unique case identifier")
    config.addinivalue_line("markers", "ref(key=value, ...): Reference links for the case")
    config.addinivalue_line(
        "markers",
        "serial(key, order=None): Run cases with the same key serially, optionally ordered",
    )
    config.addinivalue_line(
        "markers",
        "timeout(seconds): Time limit for this case instead of the project's case_timeout",
    )
    for tag, meaning in sorted(project.settings.tags.items()):
        config.addinivalue_line("markers", f"{tag}: {meaning}")


def first_docstring_line(
    docstring: str | None, *, strip_trailing_period: bool = False
) -> str | None:
    if not docstring:
        return None
    for raw_line in docstring.splitlines():
        line = raw_line.strip()
        if line:
            if strip_trailing_period and not line.endswith("..."):
                line = line.removesuffix(".").rstrip()
            return line[:MAX_CATALOGUE_TITLE_LEN] or None
    return None


def fallback_title(name: str, *, strip_test_prefix: bool = False) -> str:
    cleaned = name.removeprefix("test_") if strip_test_prefix else name
    text = cleaned.replace("_", " ").strip()
    if not text:
        return ""
    return (text[0].upper() + text[1:])[:MAX_CATALOGUE_TITLE_LEN]


def read_init_docstring(init_path: Path) -> str | None:
    if not init_path.is_file():
        return None
    try:
        tree = ast.parse(init_path.read_bytes())
    except OSError, UnicodeDecodeError, SyntaxError, ValueError:
        return None
    return first_docstring_line(ast.get_docstring(tree), strip_trailing_period=True)


def scenario_from_file(filename: str) -> str | None:
    name = PurePosixPath(filename).name
    if not name.startswith("test_") or not name.endswith(".py") or len(name) <= len("test_.py"):
        return None
    return name.removeprefix("test_").removesuffix(".py")


def validate_scenario_name(value: object) -> str:
    if (
        not isinstance(value, str)
        or not (1 <= len(value) <= _MAX_SCENARIO_NAME_LEN)
        or _SCENARIO_NAME_RE.fullmatch(value) is None
    ):
        raise ValueError("scenario must be 1 to 100 ASCII letters, digits or underscores")
    return value


def validate_case_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not (1 <= len(value) <= _MAX_CASE_ID_LEN)
        or _CASE_ID_RE.fullmatch(value) is None
    ):
        raise ValueError(
            "case_id must be a single positional string matching "
            "^[A-Z][A-Z0-9]*-[0-9]+$ (1 to 32 characters)"
        )
    return value


def validate_ref_values(raw_value: object) -> list[str]:
    items: Sequence[object]
    if isinstance(raw_value, str):
        items = (raw_value,)
    elif isinstance(raw_value, list | tuple):
        if not raw_value:
            raise ValueError("ref value list must not be empty")
        items = raw_value
    else:
        raise ValueError("must be a string or a list or tuple of strings")

    return [
        validate_single_line_text(elem, label="ref value", max_len=_MAX_REF_VALUE_LEN)
        for elem in items
    ]


def validate_timeout_marker(mark: pytest.Mark) -> timedelta:
    if mark.kwargs or len(mark.args) != 1:
        raise ValueError(_TIMEOUT_MARKER_PROBLEM)
    raw = mark.args[0]
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ValueError(_TIMEOUT_MARKER_PROBLEM)
    try:
        limit = timedelta(seconds=raw)
    except OverflowError, ValueError:
        raise ValueError(_TIMEOUT_MARKER_PROBLEM) from None
    if limit <= timedelta(0):
        raise ValueError(_TIMEOUT_MARKER_PROBLEM)
    return limit


def timeout_marker_limit(item: pytest.Item) -> timedelta | None:
    """The case's own time limit, or None when it has no valid timeout marker."""
    mark = item.get_closest_marker("timeout")
    if mark is None:
        return None
    try:
        return validate_timeout_marker(mark)
    except ValueError:
        return None


def _sort_key(serial_order: int | None, file: str, line: int, original_index: int) -> SortKey:
    if serial_order is not None:
        return (0, serial_order, file, line, original_index)
    return (1, 0, file, line, original_index)


def entry_sort_key(entry: CatalogueEntry, original_index: int) -> SortKey:
    return _sort_key(entry.serial_order, entry.file, entry.line, original_index)


def sort_items_by_stash(items: list[pytest.Item]) -> None:
    items.sort(key=lambda item: item.stash.get(SORT_KEY, _FALLBACK_SORT_KEY))


def _registered_marker_names(config: pytest.Config) -> set[str]:
    raw: object = config.getini("markers")
    if not isinstance(raw, list):
        return set()
    names: set[str] = set()
    for line in raw:
        if not isinstance(line, str):
            continue
        spec = line.split(":", 1)[0]
        name = spec.split("(", 1)[0].strip()
        if name:
            names.add(name)
    return names


def _relative_file(item_path: Path, project_root: Path) -> str:
    try:
        return item_path.relative_to(project_root).as_posix()
    except ValueError:
        try:
            return item_path.resolve().relative_to(project_root.resolve()).as_posix()
        except ValueError:
            return item_path.name


def _identity_from_nodeid(nodeid: str) -> str:
    base_nodeid = nodeid.split("[", 1)[0]
    _, sep, remainder = base_nodeid.partition("::")
    return remainder if sep else base_nodeid


def _case_identity(item: pytest.Item) -> str:
    return _identity_from_nodeid(item.nodeid)


def _check_layout(rel_file: str) -> tuple[tuple[str, str, str] | None, list[str]]:
    parts = PurePosixPath(rel_file).parts
    layout_error = (
        "case file must match workflows/<area>/<workflow>/test_<scenario>.py "
        "with plain area and workflow names"
    )
    if len(parts) != 4 or parts[0] != "workflows":
        return None, [layout_error]
    area, workflow, filename = parts[1], parts[2], parts[3]
    scenario = scenario_from_file(filename)
    try:
        validate_plain_name(area, label="area")
        validate_plain_name(workflow, label="workflow")
        validate_scenario_name(scenario)
    except ValueError:
        return None, [layout_error]
    return (area, workflow, filename.removesuffix(".py")), []


def _check_case_id(item: pytest.Item) -> tuple[str | None, list[str]]:
    marks = list(item.iter_markers(name="case_id"))
    if not marks:
        return None, ["missing required case_id marker"]
    if len(marks) > 1:
        return None, ["expected exactly one case_id marker"]
    mark = marks[0]
    if len(mark.args) != 1 or mark.kwargs:
        return None, [
            "case_id must be a single positional string matching "
            "^[A-Z][A-Z0-9]*-[0-9]+$ (1 to 32 characters)"
        ]
    try:
        return validate_case_id(mark.args[0]), []
    except ValueError as exc:
        return None, [str(exc)]


def _check_refs(
    item: pytest.Item, allowed_references: frozenset[str]
) -> tuple[list[tuple[str, str]], list[str]]:
    pairs: set[tuple[str, str]] = set()
    problems: list[str] = []
    for mark in item.iter_markers(name="ref"):
        if mark.args:
            problems.append("ref marker accepts keyword arguments only")
        elif not mark.kwargs:
            problems.append("ref marker requires at least one keyword argument")
        for key, raw_value in mark.kwargs.items():
            if key not in allowed_references:
                problems.append(f"unknown reference key '{key}'")
                continue
            try:
                values = validate_ref_values(raw_value)
            except ValueError as exc:
                problems.append(f"ref '{key}': {exc}")
                continue
            for val in values:
                pairs.add((key, val))
    return sorted(pairs), problems


def _check_tags(
    item: pytest.Item,
    allowed_tags: frozenset[str],
    external_markers: frozenset[str],
) -> tuple[list[str], list[str]]:
    tags: set[str] = set()
    problems: list[str] = []
    for mark in item.iter_markers():
        name = mark.name
        if name in FRAMEWORK_MARKERS:
            continue
        if name == "xdist_group":
            problems.append("use serial(key) instead of xdist_group")
            continue
        if name in allowed_tags:
            if mark.args or mark.kwargs:
                problems.append(f"tag '{name}' must not take arguments")
            else:
                tags.add(name)
        elif name not in external_markers:
            problems.append(f"unknown tag '{name}'")
    return sorted(tags), problems


def _check_serial(item: pytest.Item) -> tuple[tuple[str | None, int | None], list[str]]:
    marks = list(item.iter_markers(name="serial"))
    if not marks:
        return (None, None), []
    if len(marks) > 1:
        return (None, None), ["at most one serial marker is allowed"]
    mark = marks[0]
    problems: list[str] = []
    serial_key: str | None = None
    serial_order: int | None = None

    if len(mark.args) != 1:
        problems.append("serial marker requires exactly one positional key")
    else:
        try:
            serial_key = validate_plain_name(mark.args[0], label="serial key")
        except ValueError as exc:
            problems.append(str(exc))

    extra_kwargs = set(mark.kwargs) - {"order"}
    if extra_kwargs:
        problems.append("serial marker accepts only an optional 'order' keyword argument")

    if "order" in mark.kwargs:
        raw_order = mark.kwargs["order"]
        if raw_order is None:
            serial_order = None
        elif isinstance(raw_order, bool) or not isinstance(raw_order, int) or raw_order < 1:
            problems.append("serial order must be a positive integer")
        else:
            serial_order = raw_order

    return (serial_key, serial_order), problems


def _check_timeout(item: pytest.Item) -> list[str]:
    marks = list(item.iter_markers(name="timeout"))
    if not marks:
        return []
    if len(marks) > 1:
        return ["at most one timeout marker is allowed"]
    try:
        validate_timeout_marker(marks[0])
    except ValueError as exc:
        return [str(exc)]
    return []


def _declared_apps(item: pytest.Item, project_apps: frozenset[str]) -> list[str]:
    fixturenames: object = getattr(item, "fixturenames", ())
    if isinstance(fixturenames, str) or not isinstance(fixturenames, Sequence):
        return []
    matched = {name for name in fixturenames if isinstance(name, str) and name in project_apps}
    return sorted(matched)


def _variant_id(item: pytest.Item) -> str:
    callspec: object = getattr(item, "callspec", None)
    if callspec is None:
        return ""
    raw_id: object = getattr(callspec, "id", "")
    return str(raw_id) if raw_id else ""


def _item_line(item: pytest.Item) -> int:
    _, lineno, _ = item.location
    return lineno + 1 if lineno is not None and lineno >= 0 else 1


def collect_and_sort_items(
    config: pytest.Config,
    project: Project,
    items: list[pytest.Item],
) -> list[CatalogueEntry]:
    allowed_tags = frozenset(project.settings.tags)
    allowed_references = frozenset(project.settings.references)
    project_apps = frozenset(project.apps)
    project_markers = FRAMEWORK_MARKERS | allowed_tags
    external_markers = frozenset(
        (_registered_marker_names(config) - project_markers) | PYTEST_BUILTIN_MARKERS
    )

    problems: set[str] = set()
    seen_case_ids: dict[str, dict[tuple[str, str], str]] = {}
    case_ids_by_func: dict[tuple[str, str], tuple[str, set[str]]] = {}
    seen_serial_orders: dict[tuple[str, int], dict[tuple[str, str], str]] = {}
    init_doc_cache: dict[Path, str | None] = {}
    entries: list[CatalogueEntry] = []

    def _init_title(init_path: Path, folder_name: str) -> str:
        if init_path not in init_doc_cache:
            init_doc_cache[init_path] = read_init_docstring(init_path)
        return init_doc_cache[init_path] or fallback_title(folder_name)

    for item in items:
        rel_file = _relative_file(item.path, project.root)
        line = _item_line(item)
        identity = _case_identity(item)
        case_key = (rel_file, identity)
        case_label = f"{rel_file}:{line} {identity}"

        layout, layout_problems = _check_layout(rel_file)
        case_id, case_id_problems = _check_case_id(item)
        refs, ref_problems = _check_refs(item, allowed_references)
        tags, tag_problems = _check_tags(item, allowed_tags, external_markers)
        (serial_key, serial_order), serial_problems = _check_serial(item)
        timeout_problems = _check_timeout(item)

        item_problems = [
            *layout_problems,
            *case_id_problems,
            *ref_problems,
            *tag_problems,
            *serial_problems,
            *timeout_problems,
        ]
        for problem in item_problems:
            problems.add(f"{case_label}: {problem}")

        if case_id is not None:
            seen_case_ids.setdefault(case_id, {})[case_key] = case_label
            _, func_cids = case_ids_by_func.setdefault(case_key, (case_label, set()))
            func_cids.add(case_id)
        if serial_key is not None and serial_order is not None:
            seen_serial_orders.setdefault((serial_key, serial_order), {})[case_key] = case_label

        if item_problems or layout is None or case_id is None:
            continue

        area, workflow, file_stem = layout
        area_init = project.root / "workflows" / area / "__init__.py"
        workflow_init = project.root / "workflows" / area / workflow / "__init__.py"
        module_obj: object = getattr(item, "module", None)
        func_obj: object = getattr(item, "obj", None)
        module_doc = getattr(module_obj, "__doc__", None)
        func_doc = getattr(func_obj, "__doc__", None)
        raw_func_name = item.originalname if isinstance(item, pytest.Function) else item.name

        entries.append(
            CatalogueEntry(
                case_id=case_id,
                variant_id=_variant_id(item),
                node_id=item.nodeid,
                area=area,
                workflow=workflow,
                area_title=_init_title(area_init, area),
                workflow_title=_init_title(workflow_init, workflow),
                scenario_title=(
                    first_docstring_line(
                        module_doc if isinstance(module_doc, str) else None,
                        strip_trailing_period=True,
                    )
                    or fallback_title(file_stem, strip_test_prefix=True)
                ),
                case_title=(
                    first_docstring_line(func_doc if isinstance(func_doc, str) else None)
                    or fallback_title(raw_func_name, strip_test_prefix=True)
                ),
                tags=tags,
                refs=refs,
                serial_key=serial_key,
                serial_order=serial_order,
                apps=_declared_apps(item, project_apps),
                file=rel_file,
                line=line,
            )
        )

    for cid, cases in seen_case_ids.items():
        if len(cases) > 1:
            first, *rest = sorted(cases.values())
            problems.add(f"{first}: duplicate case_id '{cid}' (also on {', '.join(rest)})")

    for case_label, func_cids in case_ids_by_func.values():
        if len(func_cids) > 1:
            ids_text = ", ".join(sorted(func_cids))
            problems.add(
                f"{case_label}: parametrized variants of one function must share one case_id "
                f"(got {ids_text})"
            )

    for (key, order), cases in seen_serial_orders.items():
        if len(cases) > 1:
            first, *rest = sorted(cases.values())
            problems.add(
                f"{first}: duplicate serial order {order} for key '{key}' "
                f"(also on {', '.join(rest)})"
            )

    seen_pairs: dict[tuple[str, str], list[CatalogueEntry]] = {}
    for entry in entries:
        seen_pairs.setdefault((entry.case_id, entry.variant_id), []).append(entry)

    for (cid, _), dup_entries in seen_pairs.items():
        if len(dup_entries) > 1 and len(seen_case_ids.get(cid, {})) <= 1:
            first_entry = dup_entries[0]
            entry_identity = _identity_from_nodeid(first_entry.node_id)
            first_label = f"{first_entry.file}:{first_entry.line} {entry_identity}"
            node_ids = ", ".join(sorted(e.node_id for e in dup_entries))
            problems.add(f"{first_label}: duplicate (case_id, variant_id) for '{cid}' ({node_ids})")

    if problems:
        raise pytest.UsageError("\n".join(sorted(problems)))

    paired: list[tuple[SortKey, pytest.Item, CatalogueEntry]] = []
    for index, (item, entry) in enumerate(zip(items, entries, strict=True)):
        sort_key = entry_sort_key(entry, index)
        item.stash[SORT_KEY] = sort_key
        item.stash[CATALOGUE_ENTRY_KEY] = entry
        paired.append((sort_key, item, entry))
    paired.sort(key=lambda row: row[0])
    items[:] = [item for _, item, _ in paired]
    for _, item, entry in paired:
        if entry.serial_key is not None:
            item.add_marker(pytest.mark.xdist_group(name=entry.serial_key))
    return [entry for _, _, entry in paired]


def group_and_sort_surviving_items(project: Project, items: list[pytest.Item]) -> None:
    """Serial groups and the deterministic order for the cases left after collection errors."""
    for index, item in enumerate(items):
        (serial_key, serial_order), serial_problems = _check_serial(item)
        if serial_problems:
            serial_key, serial_order = None, None
        rel_file = _relative_file(item.path, project.root)
        item.stash[SORT_KEY] = _sort_key(serial_order, rel_file, _item_line(item), index)
        if serial_key is not None:
            item.add_marker(pytest.mark.xdist_group(name=serial_key))
    sort_items_by_stash(items)
