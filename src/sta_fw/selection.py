"""Suite loading and resolution, plus selection files and filtering."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from sta_fw.config import (
    BrowserMode,
    ConfigError,
    Project,
    format_validation_error,
    load_yaml,
    resolve_inside,
    validate_plain_name,
    validate_single_line_text,
    yaml_files,
)
from sta_fw.files import (
    DEFAULT_MAX_FILE_BYTES,
    FileReadError,
    read_bytes_bounded,
    write_bytes_atomic,
)
from sta_fw.markers import (
    CatalogueEntry,
    scenario_from_file,
    validate_case_id,
    validate_ref_values,
    validate_scenario_name,
)

MAX_SELECTION_BYTES = DEFAULT_MAX_FILE_BYTES
_MAX_SUITE_NAME_LEN = 100
_MAX_ECHO_KEY_LEN = 40
_MAX_SHOWN_VARIANT_LEN = 100


class SuiteError(Exception):
    pass


class SelectionError(Exception):
    pass


def validate_suite_path(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("path must be a string")
    parts = value.split("/")
    if not (1 <= len(parts) <= 3):
        raise ValueError("path must be area, area/workflow or area/workflow/scenario")
    validate_plain_name(parts[0], label="area")
    if len(parts) >= 2:
        validate_plain_name(parts[1], label="workflow")
    if len(parts) == 3:
        validate_scenario_name(parts[2])
    return value


def _validate_single_ref_value(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("ref value must be a single string")
    return validate_ref_values(value)[0]


class PathEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str

    @field_validator("path", mode="before")
    @classmethod
    def _validate_path(cls, value: object) -> str:
        return validate_suite_path(value)

    @property
    def parts(self) -> tuple[str, ...]:
        return tuple(self.path.split("/"))

    def format_entry(self) -> str:
        return self.path

    def matches(self, entry: CatalogueEntry) -> bool:
        parts = self.parts
        if entry.area != parts[0]:
            return False
        if len(parts) >= 2 and entry.workflow != parts[1]:
            return False
        return len(parts) < 3 or scenario_from_file(entry.file) == parts[2]


class CaseEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case: str

    @field_validator("case", mode="before")
    @classmethod
    def _validate_case(cls, value: object) -> str:
        return validate_case_id(value)

    def format_entry(self) -> str:
        return f"case: {self.case}"

    def matches(self, entry: CatalogueEntry) -> bool:
        return entry.case_id == self.case


class TagEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: str

    @field_validator("tag", mode="before")
    @classmethod
    def _validate_tag(cls, value: object) -> str:
        return validate_plain_name(value, label="tag")

    def format_entry(self) -> str:
        return f"tag: {self.tag}"

    def matches(self, entry: CatalogueEntry) -> bool:
        return self.tag in entry.tags


class RefEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    value: str

    @field_validator("key", mode="before")
    @classmethod
    def _validate_key(cls, value: object) -> str:
        return validate_plain_name(value, label="reference key")

    @field_validator("value", mode="before")
    @classmethod
    def _validate_value(cls, value: object) -> str:
        return _validate_single_ref_value(value)

    def format_entry(self) -> str:
        return f"ref: {{{self.key}: {self.value}}}"

    def matches(self, entry: CatalogueEntry) -> bool:
        return (self.key, self.value) in entry.refs


type SuiteEntry = PathEntry | CaseEntry | TagEntry | RefEntry


def _parse_suite_entry(value: object) -> SuiteEntry:
    if isinstance(value, PathEntry | CaseEntry | TagEntry | RefEntry):
        return value
    if isinstance(value, str):
        return PathEntry(path=validate_suite_path(value))
    if not isinstance(value, dict):
        raise ValueError("entry must be a path string or a mapping with 'case', 'tag' or 'ref'")
    if len(value) != 1:
        raise ValueError("entry must have exactly one of 'case', 'tag' or 'ref'")
    raw_key, raw_val = next(iter(value.items()))
    if raw_key == "case":
        return CaseEntry(case=validate_case_id(raw_val))
    if raw_key == "tag":
        return TagEntry(tag=validate_plain_name(raw_val, label="tag"))
    if raw_key == "ref":
        if not isinstance(raw_val, dict):
            raise ValueError("ref entry must be a mapping with one key and one string value")
        if len(raw_val) != 1:
            raise ValueError("ref entry must have exactly one key")
        ref_key, ref_val = next(iter(raw_val.items()))
        key = validate_plain_name(ref_key, label="reference key")
        cleaned_val = _validate_single_ref_value(ref_val)
        return RefEntry(key=key, value=cleaned_val)
    if (
        isinstance(raw_key, str)
        and len(raw_key) <= _MAX_ECHO_KEY_LEN
        and "\n" not in raw_key
        and "\r" not in raw_key
    ):
        raise ValueError(f"unknown entry key '{raw_key}'; expected 'case', 'tag' or 'ref'")
    raise ValueError("unknown entry key; expected 'case', 'tag' or 'ref'")


class Suite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    include: list[
        Annotated[
            PathEntry | CaseEntry | TagEntry | RefEntry,
            BeforeValidator(_parse_suite_entry),
        ]
    ] = Field(min_length=1)
    exclude: list[
        Annotated[
            PathEntry | CaseEntry | TagEntry | RefEntry,
            BeforeValidator(_parse_suite_entry),
        ]
    ] = Field(default_factory=list)
    browser_mode: BrowserMode | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> str:
        return validate_single_line_text(value, label="suite name", max_len=_MAX_SUITE_NAME_LEN)


def load_suites(project: Project) -> dict[str, Suite]:
    suites_dir = project.root / "suites"
    if not suites_dir.exists() and not suites_dir.is_symlink():
        return {}
    resolved_suites_dir = resolve_inside(suites_dir, project.root)
    if not resolved_suites_dir.is_dir():
        return {}
    allowed_tags = frozenset(project.settings.tags)
    allowed_references = frozenset(project.settings.references)
    suites: dict[str, Suite] = {}

    for suite_path in yaml_files(suites_dir):
        rel = suite_path.relative_to(project.root).as_posix()
        resolved_suite = resolve_inside(suite_path, resolved_suites_dir, root=project.root)
        if not resolved_suite.is_file():
            continue
        suite_key = suite_path.stem
        try:
            validate_plain_name(suite_key, label="suite name")
        except ValueError as exc:
            raise ConfigError(f"{rel}: {exc}") from None
        suite_data = load_yaml(resolved_suite, project.root, rel=rel)
        try:
            suite = Suite.model_validate(suite_data)
        except ValidationError as exc:
            raise ConfigError(format_validation_error(rel, exc)) from None

        problems: list[str] = []
        for section, entries in (("include", suite.include), ("exclude", suite.exclude)):
            for index, entry in enumerate(entries):
                if isinstance(entry, TagEntry) and entry.tag not in allowed_tags:
                    problems.append(f"{rel}: {section}.{index}: unknown tag '{entry.tag}'")
                elif isinstance(entry, RefEntry) and entry.key not in allowed_references:
                    problems.append(
                        f"{rel}: {section}.{index}: unknown reference key '{entry.key}'"
                    )
        if problems:
            raise ConfigError("; ".join(problems))
        suites[suite_key] = suite

    return suites


def resolve_suite(
    suite: Suite,
    catalogue: Sequence[CatalogueEntry],
) -> list[tuple[str, str]]:
    unmatched = list(
        dict.fromkeys(
            entry.format_entry()
            for entry in (*suite.include, *suite.exclude)
            if not any(entry.matches(item) for item in catalogue)
        )
    )
    if unmatched:
        joined = ", ".join(unmatched)
        raise SuiteError(f"Suite '{suite.name}' has entries matching no cases: {joined}")

    selected = [
        (item.case_id, item.variant_id)
        for item in catalogue
        if any(entry.matches(item) for entry in suite.include)
        and not any(entry.matches(item) for entry in suite.exclude)
    ]
    if not selected:
        raise SuiteError(f"Suite '{suite.name}' matched no cases after exclusions")
    return selected


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise SelectionError("Selection file contains a duplicate JSON key")
        obj[key] = value
    return obj


def _validate_selection_pairs(pairs: Sequence[tuple[object, object]]) -> list[tuple[str, str]]:
    if not pairs:
        raise SelectionError("Selection must not be empty")
    validated: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_case_id, raw_variant_id in pairs:
        if not isinstance(raw_case_id, str) or not isinstance(raw_variant_id, str):
            raise SelectionError(
                "Selection entries must be objects with 'case_id' and 'variant_id' strings"
            )
        try:
            case_id = validate_case_id(raw_case_id)
        except ValueError:
            raise SelectionError("Selection contains an invalid case_id") from None
        pair = (case_id, raw_variant_id)
        if pair in seen:
            raise SelectionError("Selection contains a duplicate (case_id, variant_id) pair")
        seen.add(pair)
        validated.append(pair)
    return validated


def write_selection(
    path: Path,
    pairs: Sequence[tuple[str, str]],
    *,
    max_bytes: int = MAX_SELECTION_BYTES,
) -> None:
    validated = _validate_selection_pairs(pairs)
    payload = json.dumps(
        [{"case_id": case_id, "variant_id": variant_id} for case_id, variant_id in validated],
        indent=2,
    ).encode("utf-8")
    if len(payload) > max_bytes:
        raise SelectionError(f"Selection file exceeds the {max_bytes}-byte size limit")
    write_bytes_atomic(path, payload)


def read_selection(
    path: Path,
    *,
    max_bytes: int = MAX_SELECTION_BYTES,
) -> list[tuple[str, str]]:
    try:
        raw = read_bytes_bounded(path, max_bytes=max_bytes)
    except FileReadError as exc:
        if exc.reason == "missing":
            raise SelectionError("Selection file not found") from None
        if exc.reason == "not_a_file":
            raise SelectionError("Selection path is not a file") from None
        if exc.reason == "too_large":
            raise SelectionError(
                f"Selection file exceeds the {max_bytes}-byte size limit"
            ) from None
        raise SelectionError("Selection file could not be read") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SelectionError("Selection file is not valid UTF-8") from None
    try:
        data: object = json.loads(text, object_pairs_hook=_strict_object_pairs)
    except ValueError, RecursionError:
        # Covers JSONDecodeError, oversized integer literals and deeply nested inputs.
        raise SelectionError("Selection file is not valid JSON") from None
    if not isinstance(data, list):
        raise SelectionError("Selection file must contain a JSON list")
    if not data:
        raise SelectionError("Selection file must not be empty")

    raw_pairs: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict) or set(item) != {"case_id", "variant_id"}:
            raise SelectionError(
                "Selection entries must be objects with 'case_id' and 'variant_id' strings"
            )
        raw_case_id = item["case_id"]
        raw_variant_id = item["variant_id"]
        if not isinstance(raw_case_id, str) or not isinstance(raw_variant_id, str):
            raise SelectionError(
                "Selection entries must be objects with 'case_id' and 'variant_id' strings"
            )
        raw_pairs.append((raw_case_id, raw_variant_id))
    return _validate_selection_pairs(raw_pairs)


def _is_safe_variant_id(variant_id: str) -> bool:
    return (
        len(variant_id) <= _MAX_SHOWN_VARIANT_LEN
        and "\n" not in variant_id
        and "\r" not in variant_id
        and variant_id.isprintable()
    )


def _format_pair(pair: tuple[str, str]) -> str:
    case_id, variant_id = pair
    if not variant_id:
        return case_id
    if _is_safe_variant_id(variant_id):
        return f"{case_id}[{variant_id}]"
    return f"{case_id} (variant id not shown)"


def apply_selection[T](
    items: list[T],
    entries: Sequence[CatalogueEntry],
    pairs: Sequence[tuple[str, str]],
) -> list[T]:
    validated = _validate_selection_pairs(pairs)
    counts: dict[tuple[str, str], int] = {}
    for entry in entries:
        key = (entry.case_id, entry.variant_id)
        counts[key] = counts.get(key, 0) + 1

    missing: list[str] = []
    ambiguous: list[str] = []
    for pair in validated:
        matched = counts.get(pair, 0)
        if matched == 0:
            missing.append(_format_pair(pair))
        elif matched > 1:
            ambiguous.append(_format_pair(pair))

    problems: list[str] = []
    if missing:
        problems.append(f"selection pairs matched no collected case: {', '.join(missing)}")
    if ambiguous:
        problems.append(
            f"selection pairs matched more than one collected case: {', '.join(ambiguous)}"
        )
    if problems:
        raise SelectionError("; ".join(problems))

    selected_set = set(validated)
    kept: list[T] = []
    deselected: list[T] = []
    for item, entry in zip(items, entries, strict=True):
        if (entry.case_id, entry.variant_id) in selected_set:
            kept.append(item)
        else:
            deselected.append(item)
    items[:] = kept
    return deselected
