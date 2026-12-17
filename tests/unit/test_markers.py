from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from sta_fw.markers import (
    CatalogueEntry,
    entry_sort_key,
    fallback_title,
    first_docstring_line,
    read_init_docstring,
    scenario_from_file,
    validate_case_id,
    validate_ref_values,
    validate_scenario_name,
    validate_timeout_marker,
)


def _entry(
    *,
    case_id: str = "ORD-1",
    file: str = "workflows/sales/orders/test_a.py",
    line: int = 1,
    serial_key: str | None = None,
    serial_order: int | None = None,
) -> CatalogueEntry:
    return CatalogueEntry(
        case_id=case_id,
        variant_id="",
        node_id=f"{file}::test_case",
        area="sales",
        workflow="orders",
        area_title="Sales",
        workflow_title="Orders",
        scenario_title="A",
        case_title="Case",
        tags=[],
        refs=[],
        serial_key=serial_key,
        serial_order=serial_order,
        apps=[],
        file=file,
        line=line,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Single line.", "Single line."),
        ("  Trimmed line.  \n\nSecond paragraph.", "Trimmed line."),
        ("\n\n  Leading blanks.\nDetails.", "Leading blanks."),
        ("", None),
        ("   \n\t  \n ", None),
        (None, None),
        ("x" * 250, "x" * 200),
        ("  " + "y" * 220 + "  ", "y" * 200),
    ],
    ids=[
        "single-line",
        "multiline-trimmed",
        "leading-blank-lines",
        "empty",
        "whitespace-only",
        "none",
        "truncated-to-200",
        "stripped-before-truncating",
    ],
)
def test_first_docstring_line(raw: str | None, expected: str | None) -> None:
    assert first_docstring_line(raw) == expected


@pytest.mark.parametrize(
    ("name", "strip_test_prefix", "expected"),
    [
        ("order_to_delivery", False, "Order to delivery"),
        ("sales", False, "Sales"),
        ("test_order_status_propagates", True, "Order status propagates"),
        ("test_paid_order", True, "Paid order"),
        ("test_test_nested", True, "Test nested"),
        ("test_API_health", True, "API health"),
        ("test_only_not_stripped", False, "Test only not stripped"),
        ("a" * 250, False, "A" + "a" * 199),
    ],
    ids=[
        "workflow-folder",
        "single-word",
        "scenario-file-stem",
        "case-function",
        "double-test-prefix",
        "preserves-acronyms",
        "prefix-kept-when-disabled",
        "truncated-to-200",
    ],
)
def test_fallback_title(name: str, strip_test_prefix: bool, expected: str) -> None:
    assert fallback_title(name, strip_test_prefix=strip_test_prefix) == expected


@pytest.mark.parametrize(
    ("docstring", "expected"),
    [
        ("Sales workflows.\n\nMore details.", "Sales workflows"),
        ("Sales workflows", "Sales workflows"),
        ("Sales workflows...", "Sales workflows..."),
        ("", None),
    ],
    ids=["period", "no-period", "ellipsis", "empty"],
)
def test_read_init_docstring_parses_without_importing(
    tmp_path: Path, docstring: str, expected: str | None
) -> None:
    init_file = tmp_path / "__init__.py"
    init_file.write_text(
        f'"""{docstring}"""\n\nraise RuntimeError("must never execute")\n',
        encoding="utf-8",
    )

    assert read_init_docstring(init_file) == expected


def test_read_init_docstring_honours_utf8_bom(tmp_path: Path) -> None:
    init_file = tmp_path / "__init__.py"
    init_file.write_bytes(b'\xef\xbb\xbf"""Sales workflows."""\n')

    assert read_init_docstring(init_file) == "Sales workflows"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "# comment only\nx = 1\n",
        '"""   \n  """\n',
        "def broken(:\n",
    ],
    ids=["missing-file", "empty", "no-docstring", "blank-docstring", "syntax-error"],
)
def test_read_init_docstring_returns_none_when_unavailable(
    tmp_path: Path, content: str | None
) -> None:
    init_file = tmp_path / "__init__.py"
    if content is not None:
        init_file.write_text(content, encoding="utf-8")

    assert read_init_docstring(init_file) is None


@pytest.mark.parametrize(
    "valid_id",
    ["A-1", "ORD-001", "A1B2-99999", "A" * 20 + "-" + "1" * 11],
    ids=["shortest", "standard", "alphanumeric-prefix", "max-32-chars"],
)
def test_validate_case_id_accepts_valid_ids(valid_id: str) -> None:
    assert validate_case_id(valid_id) == valid_id


@pytest.mark.parametrize(
    "bad_id",
    [
        "ord-1",
        "ORD1",
        "1ORD-1",
        "ORD-",
        "-1",
        "ORD-1\n",
        "A" * 21 + "-" + "1" * 11,
        "",
        123,
    ],
    ids=[
        "lowercase",
        "missing-hyphen",
        "leading-digit",
        "missing-number",
        "missing-prefix",
        "trailing-newline",
        "33-chars",
        "empty",
        "non-string",
    ],
)
def test_validate_case_id_rejects_invalid_without_echoing(bad_id: object) -> None:
    with pytest.raises(ValueError, match="case_id") as exc_info:
        validate_case_id(bad_id)

    message = str(exc_info.value)
    if isinstance(bad_id, str) and bad_id:
        assert bad_id not in message


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PROJ-123", ["PROJ-123"]),
        (["PROJ-2", "PROJ-1"], ["PROJ-2", "PROJ-1"]),
        (("REQ-1", "REQ-2"), ["REQ-1", "REQ-2"]),
        ("x" * 100, ["x" * 100]),
    ],
    ids=["single-string", "list-of-strings", "tuple-of-strings", "max-100-chars"],
)
def test_validate_ref_values_accepts_valid_inputs(raw: object, expected: list[str]) -> None:
    assert validate_ref_values(raw) == expected


@pytest.mark.parametrize(
    "bad_value",
    [
        "",
        "   ",
        "x" * 101,
        " " * 100 + "ok",
        "line1\nline2",
        "line1\rline2",
        123,
        True,
        None,
        [],
        (),
        ["PROJ-1", 42],
        ["PROJ-1", "y" * 101],
        ["PROJ-1", ""],
    ],
    ids=[
        "empty-string",
        "blank-string",
        "101-chars",
        "padded-over-100-chars",
        "newline",
        "carriage-return",
        "int",
        "bool",
        "none",
        "empty-list",
        "empty-tuple",
        "list-with-int",
        "list-with-101-chars",
        "list-with-empty-string",
    ],
)
def test_validate_ref_values_rejects_invalid_without_echoing(bad_value: object) -> None:
    pattern = r"(must be a string|must not be empty|1 to 100 characters)"
    with pytest.raises(ValueError, match=pattern) as exc_info:
        validate_ref_values(bad_value)

    message = str(exc_info.value)
    if isinstance(bad_value, str) and len(bad_value) > 10:
        assert bad_value not in message


def test_entry_sort_key_orders_serial_then_file_then_line_then_position() -> None:
    entries = [
        _entry(case_id="U-1", file="workflows/sales/orders/test_b.py", line=5),
        _entry(
            case_id="S-2",
            file="workflows/sales/orders/test_a.py",
            line=5,
            serial_key="k",
            serial_order=2,
        ),
        _entry(case_id="U-3", file="workflows/sales/orders/test_a.py", line=20),
        _entry(
            case_id="S-1",
            file="workflows/sales/orders/test_b.py",
            line=10,
            serial_key="k",
            serial_order=1,
        ),
        _entry(case_id="U-2", file="workflows/sales/orders/test_a.py", line=10),
        _entry(case_id="S-3", file="workflows/sales/orders/test_a.py", line=20, serial_key="k"),
    ]

    ordered = [
        entry.case_id
        for _, entry in sorted(
            enumerate(entries),
            key=lambda pair: entry_sort_key(pair[1], pair[0]),
        )
    ]

    assert ordered == ["S-1", "S-2", "U-2", "U-3", "S-3", "U-1"]


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("test_order_status.py", "order_status"),
        ("workflows/sales/orders/test_3ds.py", "3ds"),
        ("test_a-b.py", "a-b"),
        ("test_.py", None),
        ("helper.py", None),
        ("test_order.txt", None),
        ("", None),
    ],
    ids=[
        "plain-filename",
        "posix-path-digit-scenario",
        "hyphen-extracted-before-validation",
        "empty-scenario",
        "missing-test-prefix",
        "wrong-suffix",
        "empty-string",
    ],
)
def test_scenario_from_file(filename: str, expected: str | None) -> None:
    assert scenario_from_file(filename) == expected


@pytest.mark.parametrize(
    "valid_name",
    ["3ds", "order_status", "Order_2", "_leading", "a" * 100],
    ids=["starts-with-digit", "snake-case", "mixed-case", "leading-underscore", "max-100-chars"],
)
def test_validate_scenario_name_accepts_valid_names(valid_name: str) -> None:
    assert validate_scenario_name(valid_name) == valid_name


@pytest.mark.parametrize(
    "bad_name",
    ["", "a-b", "..", "a/b", "order\n", "café", "a" * 101, None, 123],
    ids=[
        "empty",
        "hyphen",
        "dots",
        "slash",
        "newline",
        "non-ascii",
        "over-100-chars",
        "none",
        "int",
    ],
)
def test_validate_scenario_name_rejects_invalid_without_echoing(bad_name: object) -> None:
    with pytest.raises(ValueError, match="scenario") as exc_info:
        validate_scenario_name(bad_name)

    message = str(exc_info.value)
    if isinstance(bad_name, str) and len(bad_name) > 2:
        assert bad_name not in message


@dataclass(frozen=True)
class _FakeMark:
    name: str
    args: tuple[object, ...]
    kwargs: dict[str, object] = field(default_factory=dict)


def _timeout_mark(*args: object, **kwargs: object) -> pytest.Mark:
    # The repo's strict markers do not list `timeout`; only projects register it.
    return cast(pytest.Mark, _FakeMark("timeout", args, kwargs))


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((1,), timedelta(seconds=1)),
        ((90,), timedelta(seconds=90)),
        ((0.5,), timedelta(milliseconds=500)),
    ],
    ids=["one-second", "int", "float"],
)
def test_validate_timeout_marker_accepts_positive_numbers(
    args: tuple[object, ...], expected: timedelta
) -> None:
    assert validate_timeout_marker(_timeout_mark(*args)) == expected


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((0,), {}),
        ((-1,), {}),
        ((0.0000001,), {}),
        ((True,), {}),
        (("5",), {}),
        ((None,), {}),
        ((float("nan"),), {}),
        ((float("inf"),), {}),
        ((10**30,), {}),
        ((), {}),
        ((1, 2), {}),
        ((), {"seconds": 5}),
        ((5,), {"method": "thread"}),
    ],
    ids=[
        "zero",
        "negative",
        "below-a-microsecond",
        "bool",
        "string",
        "none",
        "nan",
        "infinite",
        "too-large",
        "no-argument",
        "two-arguments",
        "keyword-only",
        "extra-keyword",
    ],
)
def test_validate_timeout_marker_refuses_bad_values(
    args: tuple[object, ...], kwargs: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="exactly one positional number of seconds"):
        validate_timeout_marker(_timeout_mark(*args, **kwargs))
