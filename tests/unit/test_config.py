from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from sta_fw.config import (
    RESERVED_APP_NAMES,
    RESERVED_TAGS,
    AppEnvironment,
    ConfigError,
    EnvironmentConfig,
    load_project,
    load_yaml,
    parse_duration,
    production_refusals,
    resolve_inside,
    validate_plain_name,
    validate_secret_name,
    validate_single_line_text,
    validate_url,
)


def _write_project(
    root: Path,
    *,
    automation_yaml: str = "name: Acme Rollout\n",
    apps: tuple[str, ...] = ("shop", "wms"),
    environments: dict[str, str] | None = None,
) -> Path:
    (root / "automation.yaml").write_text(automation_yaml, encoding="utf-8")
    for app in apps:
        (root / "apps" / app).mkdir(parents=True, exist_ok=True)
    if environments is None:
        environments = {
            "qa": (
                "production: false\n"
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://qa.shop.example.com\n"
                "    api_url: https://qa.shop.example.com/api\n"
                "    timeout_ms: 15000\n"
                "    secrets: [SHOP_USER, SHOP_PASSWORD]\n"
                "  wms:\n"
                "    api_url: https://qa.wms.example.com\n"
                "    secrets: [WMS_TOKEN]\n"
            ),
            "prod": (
                "production: true\n"
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://shop.example.com\n"
                "  wms:\n"
                "    api_url: https://wms.example.com\n"
            ),
        }
    envs_dir = root / "environments"
    envs_dir.mkdir(parents=True, exist_ok=True)
    for env_name, body in environments.items():
        (envs_dir / f"{env_name}.yaml").write_text(body, encoding="utf-8")
    return root


def test_loads_valid_project_and_applies_defaults(tmp_path: Path) -> None:
    _write_project(tmp_path)
    (tmp_path / "apps" / "__pycache__").mkdir()
    (tmp_path / "apps" / ".hidden").mkdir()
    (tmp_path / "apps" / "__init__.py").write_text("", encoding="utf-8")

    project = load_project(tmp_path)

    assert project.root == tmp_path
    assert project.apps == ("shop", "wms")
    assert list(project.environments) == ["prod", "qa"]
    assert project.default_environment == "prod"

    s = project.settings
    assert s.name == "Acme Rollout"
    assert s.output_folder is None
    assert s.work_folder is None
    assert s.parallel_limit == 4
    assert s.default_environment is None
    assert set(s.tags) == {"smoke", "regression", "p1", "p2", "p3", "read_only", "no_screenshots"}
    assert all(meaning.strip() for meaning in s.tags.values())
    assert set(s.references) == {"jira"}
    assert s.eventually_within == timedelta(seconds=60)
    assert s.eventually_every == timedelta(seconds=2)
    assert s.case_timeout == timedelta(minutes=15)
    # A second run can create an order or ticket twice, so retrying is opt-in.
    assert s.retry_failed_cases is False
    assert s.screenshots_on_failure is True
    assert s.allure_report is True
    assert s.traces == "failed"
    assert s.show_browser is True
    assert s.browser_mode == "clean"
    assert s.session_folder == "work"
    assert s.my_browser == "msedge"
    assert s.my_browser_profile == "Default"

    qa = project.environments["qa"]
    assert qa.production is False
    assert qa.apps["shop"].ui_url == "https://qa.shop.example.com"
    assert qa.apps["shop"].api_url == "https://qa.shop.example.com/api"
    assert qa.apps["shop"].timeout_ms == 15_000
    assert qa.apps["shop"].secrets == ("SHOP_USER", "SHOP_PASSWORD")
    assert qa.apps["wms"].ui_url is None
    assert qa.apps["wms"].timeout_ms == 10_000

    prod = project.environments["prod"]
    assert prod.production is True
    assert prod.apps["shop"].secrets == ()
    assert prod.apps["shop"].timeout_ms == 10_000


def test_configured_default_environment_and_reserved_tags(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        automation_yaml=(
            "name: '  Demo Project  '\n"
            "default_environment: qa\n"
            "parallel_limit: 8\n"
            "case_timeout: 10m\n"
            "eventually_within: 90s\n"
            "eventually_every: 5s\n"
            "screenshots_on_failure: false\n"
            "allure_report: false\n"
            "traces: all\n"
            "show_browser: false\n"
            "tags:\n"
            "  smoke: Quick checks\n"
            "references:\n"
            "  requirement: Product requirement id\n"
        ),
    )

    project = load_project(tmp_path)

    assert project.default_environment == "qa"
    assert project.settings.name == "Demo Project"
    assert project.settings.parallel_limit == 8
    assert project.settings.case_timeout == timedelta(minutes=10)
    assert project.settings.eventually_within == timedelta(seconds=90)
    assert project.settings.eventually_every == timedelta(seconds=5)
    assert project.settings.screenshots_on_failure is False
    assert project.settings.allure_report is False
    assert project.settings.traces == "all"
    assert project.settings.show_browser is False
    assert project.settings.tags["smoke"] == "Quick checks"
    for reserved in RESERVED_TAGS:
        assert reserved in project.settings.tags
    assert project.settings.references == {"requirement": "Product requirement id"}


def test_project_with_no_apps_directory_loads(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=(),
        environments={"qa": "production: false\napps: {}\n"},
    )

    project = load_project(tmp_path)

    assert project.apps == ()
    assert project.environments["qa"].apps == {}


def test_missing_automation_yaml_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"automation\.yaml"):
        load_project(tmp_path)


def test_unknown_key_in_automation_yaml_refused_without_leaking_value(tmp_path: Path) -> None:
    sentinel = "SENTINEL_TOP_SECRET_12345"
    _write_project(
        tmp_path,
        automation_yaml=f"name: Demo\npassword: {sentinel}\n",
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "automation.yaml" in message
    assert "password" in message
    assert sentinel not in message


def test_unknown_key_in_app_block_refused_without_leaking_value(tmp_path: Path) -> None:
    sentinel = "SENTINEL_APP_SECRET_67890"
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={
            "qa": (
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://qa.shop.example.com\n"
                f"    password: {sentinel}\n"
            ),
        },
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "environments/qa.yaml" in message
    assert "apps.shop.password" in message
    assert sentinel not in message


def test_missing_app_in_environment_names_environment_and_app(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop", "wms"),
        environments={
            "qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n",
        },
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "qa" in message
    assert "wms" in message


def test_extra_app_in_environment_names_environment_and_app(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={
            "qa": (
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://qa.shop.example.com\n"
                "  billing:\n"
                "    api_url: https://qa.billing.example.com\n"
            ),
        },
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "qa" in message
    assert "billing" in message


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://user:SENTINEL_URL_SECRET@example.com",
        "https://user@example.com",
        "https://example.com/path?token=SENTINEL_URL_SECRET",
        "https://example.com/path#SENTINEL_URL_SECRET",
        "ftp://example.com",
        "https://",
        "https:///only-path",
        "http://[SENTINEL_URL_SECRET",
    ],
    ids=[
        "user-and-password",
        "user-only",
        "query",
        "fragment",
        "ftp-scheme",
        "no-host",
        "no-host-with-path",
        "unparseable-host",
    ],
)
def test_bad_urls_refused_without_leaking_value(tmp_path: Path, bad_url: str) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={"qa": f"apps:\n  shop:\n    ui_url: '{bad_url}'\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "environments/qa.yaml" in message
    assert "apps.shop.ui_url" in message
    assert "SENTINEL_URL_SECRET" not in message
    assert bad_url not in message


@pytest.mark.parametrize(
    "secrets_yaml",
    [
        "[shop_user]",
        "[PATH]",
        "[HOME]",
        "[PYTHONPATH]",
        "[LD_PRELOAD]",
        "[LC_ALL]",
        "[TEMP]",
        "[XDG_CURRENT_DESKTOP]",
        "[PLAYWRIGHT_BROWSERS_PATH]",
        "[STA_FW_X]",
        "[SHOP_USER, SHOP_USER]",
    ],
    ids=[
        "lowercase",
        "reserved-path",
        "reserved-home",
        "reserved-pythonpath",
        "reserved-ld-preload",
        "reserved-lc-all",
        "reserved-temp",
        "reserved-desktop-session",
        "reserved-browser-location",
        "reserved-sta-fw-prefix",
        "duplicate",
    ],
)
def test_invalid_secret_names_refused(tmp_path: Path, secrets_yaml: str) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={
            "qa": (
                "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"
                f"    secrets: {secrets_yaml}\n"
            ),
        },
    )

    with pytest.raises(ConfigError, match=r"environments/qa\.yaml: apps\.shop\.secrets"):
        load_project(tmp_path)


@pytest.mark.parametrize(
    ("field_yaml", "expected_field"),
    [
        ("parallel_limit: 0", "parallel_limit"),
        ("parallel_limit: 33", "parallel_limit"),
        ("parallel_limit: true", "parallel_limit"),
        ("traces: sometimes", "traces"),
        ("case_timeout: 0s", "case_timeout"),
        ("case_timeout: 0", "case_timeout"),
        ("eventually_within: soon", "eventually_within"),
        ("eventually_within: -1m", "eventually_within"),
        ("eventually_within: 1.5h", "eventually_within"),
        ("eventually_within: 60", "eventually_within"),
        ("screenshots_on_failure: 'yes'", "screenshots_on_failure"),
        ("allure_report: 1", "allure_report"),
        ("show_browser: 'no'", "show_browser"),
        ("tags:\n  Smoke: Bad uppercase", "tags"),
        ("tags:\n  p-1: Bad hyphen", "tags"),
        (f"tags:\n  {'a' * 41}: Too long", "tags"),
        ('tags:\n  smoke: "line1\\nline2"', "tags"),
        ("references:\n  Jira: Bad uppercase", "references"),
    ],
    ids=[
        "parallel-limit-0",
        "parallel-limit-33",
        "parallel-limit-bool",
        "traces-invalid",
        "case-timeout-0s",
        "case-timeout-0-int",
        "eventually-within-word",
        "eventually-within-negative",
        "eventually-within-float",
        "eventually-within-no-unit",
        "screenshots-not-bool",
        "allure-not-bool",
        "show-browser-not-bool",
        "tag-uppercase",
        "tag-hyphen",
        "tag-too-long",
        "tag-meaning-newline",
        "ref-uppercase",
    ],
)
def test_invalid_automation_settings_refused(
    tmp_path: Path, field_yaml: str, expected_field: str
) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        automation_yaml=f"name: Demo\n{field_yaml}\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "automation.yaml" in message
    assert expected_field in message


@pytest.mark.parametrize(
    "bad_name",
    [
        "''",
        "'   '",
        f"'{'x' * 61}'",
        '"Line 1\\nLine 2"',
        '"Line 1\\rLine 2"',
        f"'{' ' * 60}ok'",
    ],
    ids=[
        "empty",
        "blank",
        "over-60-chars",
        "newline",
        "carriage-return",
        "padded-over-60-chars",
    ],
)
def test_invalid_project_name_refused(tmp_path: Path, bad_name: str) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        automation_yaml=f"name: {bad_name}\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError, match=r"automation\.yaml: name"):
        load_project(tmp_path)


@pytest.mark.parametrize(
    "timeout_val",
    ["0", "120001", "true"],
    ids=["zero", "over-max", "bool"],
)
def test_invalid_timeout_ms_refused(tmp_path: Path, timeout_val: str) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={
            "qa": (
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://qa.shop.example.com\n"
                f"    timeout_ms: {timeout_val}\n"
            ),
        },
    )

    with pytest.raises(ConfigError, match=r"environments/qa\.yaml: apps\.shop\.timeout_ms"):
        load_project(tmp_path)


def test_default_environment_missing_file_refused(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        automation_yaml="name: Demo\ndefault_environment: staging\n",
    )

    with pytest.raises(ConfigError, match="staging"):
        load_project(tmp_path)


def test_no_environments_refused(tmp_path: Path) -> None:
    (tmp_path / "automation.yaml").write_text("name: Demo\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="environment"):
        load_project(tmp_path)


def test_invalid_environment_file_stem_refused(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={"QA": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError, match=r"environments/QA\.yaml"):
        load_project(tmp_path)


def test_invalid_app_folder_name_refused(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("Shop",),
        environments={"qa": "apps: {}\n"},
    )

    with pytest.raises(ConfigError, match="apps/Shop"):
        load_project(tmp_path)


def test_yaml_syntax_error_reports_location_and_hides_sentinel(tmp_path: Path) -> None:
    sentinel = "SUPER_SECRET_YAML_SENTINEL_XYZ"
    _write_project(
        tmp_path,
        automation_yaml=f"name: Demo\nbroken: [unclosed {sentinel}\n",
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert message.startswith("automation.yaml, line ")
    assert ", column " in message
    assert message.endswith(": not valid YAML")
    assert sentinel not in message


def test_non_utf8_file_raises_config_error(tmp_path: Path) -> None:
    _write_project(tmp_path)
    (tmp_path / "environments" / "qa.yaml").write_bytes(b"\xff\xfeinvalid")

    with pytest.raises(ConfigError, match=r"^environments/qa\.yaml: not UTF-8 text$"):
        load_project(tmp_path)


def test_empty_automation_yaml_raises_config_error(tmp_path: Path) -> None:
    _write_project(tmp_path, automation_yaml="   \n# comment only\n")

    with pytest.raises(ConfigError, match=r"automation\.yaml"):
        load_project(tmp_path)


def test_environment_file_with_list_top_level_raises_config_error(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={"qa": "- item1\n- item2\n"},
    )

    with pytest.raises(ConfigError, match=r"environments/qa\.yaml"):
        load_project(tmp_path)


def test_helpers_validate_valid_inputs() -> None:
    assert validate_plain_name("qa_1") == "qa_1"
    assert parse_duration("60s") == timedelta(seconds=60)
    assert parse_duration("15m") == timedelta(minutes=15)
    assert parse_duration("4h") == timedelta(hours=4)
    assert validate_url("https://shop.example.com:8443/app") == "https://shop.example.com:8443/app"
    assert validate_secret_name("SHOP_TOKEN_2") == "SHOP_TOKEN_2"


def test_duplicate_key_refused_with_location(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        environments={
            "prod": (
                "production: true\n"
                "apps:\n"
                "  shop:\n"
                "    ui_url: https://shop.example.com\n"
                "production: false\n"
            )
        },
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    assert str(exc_info.value) == "environments/prod.yaml, line 5, column 1: a key is given twice"


def test_eventually_every_larger_than_within_refused_naming_both_keys(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        automation_yaml="name: Demo\neventually_within: 2s\neventually_every: 5s\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "automation.yaml" in message
    assert "eventually_every" in message
    assert "eventually_within" in message


def test_default_eventually_every_larger_than_custom_within_refused(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        automation_yaml="name: Demo\neventually_within: 1s\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "eventually_every" in message
    assert "eventually_within" in message


@pytest.mark.parametrize(
    "typed_line",
    [
        "parallel_limit: !!int SENTINEL_TYPED",
        "allure_report: !!bool SENTINEL_TYPED",
        "day: !!timestamp unknown",
        "count: !!int ''",
    ],
    ids=["int", "bool", "timestamp", "empty-int"],
)
def test_typed_scalar_that_does_not_convert_hides_the_value(
    tmp_path: Path, typed_line: str
) -> None:
    _write_project(tmp_path, automation_yaml=f"name: Demo\n{typed_line}\n")

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    assert str(exc_info.value) == "automation.yaml: not valid YAML"


def test_environment_file_suffix_is_matched_exactly(tmp_path: Path) -> None:
    _write_project(tmp_path)
    (tmp_path / "environments" / "stage.YAML").write_text("apps: {}\n", encoding="utf-8")

    project = load_project(tmp_path)

    assert list(project.environments) == ["prod", "qa"]


def test_merge_keys_are_not_duplicate_keys(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        environments={
            "qa": (
                "defaults: &defaults\n"
                "  timeout_ms: 20000\n"
                "apps:\n"
                "  shop:\n"
                "    <<: *defaults\n"
                "    ui_url: https://qa.shop.example.com\n"
                "  wms:\n"
                "    <<: *defaults\n"
                "    api_url: https://qa.wms.example.com\n"
                "    timeout_ms: 5000\n"
            )
        },
    )

    with pytest.raises(ConfigError, match="defaults: Extra inputs are not permitted"):
        load_project(tmp_path)


def test_merge_key_inherits_and_overrides(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        environments={
            "qa": (
                "apps:\n"
                "  shop: &shop\n"
                "    ui_url: https://qa.shop.example.com\n"
                "    timeout_ms: 20000\n"
                "  wms:\n"
                "    <<: *shop\n"
                "    ui_url: https://qa.wms.example.com\n"
                "    timeout_ms: 5000\n"
            )
        },
    )

    apps = load_project(tmp_path).environments["qa"].apps

    assert apps["shop"].timeout_ms == 20000
    assert apps["wms"].timeout_ms == 5000
    assert apps["wms"].ui_url == "https://qa.wms.example.com"


@pytest.mark.parametrize(
    "app_name",
    [
        "page",
        "browser",
        "context",
        "browser_name",
        "api",
        "fake",
        "data",
        "step",
        "config",
        "request",
        "cache",
        "monkeypatch",
        "tmp_path",
        "pytester",
        "worker_id",
        "testrun_uid",
    ],
    ids=[
        "page",
        "browser",
        "context",
        "browser_name",
        "api",
        "fake",
        "data",
        "step",
        "config",
        "request",
        "cache",
        "monkeypatch",
        "tmp_path",
        "pytester",
        "worker_id",
        "testrun_uid",
    ],
)
def test_reserved_app_folder_name_refused(tmp_path: Path, app_name: str) -> None:
    _write_project(
        tmp_path,
        apps=(app_name,),
        environments={"qa": f"apps:\n  {app_name}:\n    ui_url: https://qa.example.com\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert f"apps/{app_name}" in message
    assert "fixture" in message.lower()


def test_all_required_fixture_names_are_reserved() -> None:
    expected = {
        "page",
        "browser",
        "context",
        "browser_name",
        "api",
        "fake",
        "data",
        "step",
        "config",
        "request",
        "cache",
        "capfd",
        "capfdbinary",
        "caplog",
        "capsys",
        "capsysbinary",
        "doctest_namespace",
        "monkeypatch",
        "pytestconfig",
        "record_property",
        "record_testsuite_property",
        "record_xml_attribute",
        "recwarn",
        "subtests",
        "tmp_path",
        "tmp_path_factory",
        "tmpdir",
        "tmpdir_factory",
        "pytester",
        "testdir",
        "worker_id",
        "testrun_uid",
        "capteesys",
        "anyio_backend",
        "anyio_backend_name",
        "anyio_backend_options",
        "free_tcp_port",
        "free_tcp_port_factory",
        "free_udp_port",
        "free_udp_port_factory",
        "linecomp",
        "playwright",
        "browser_type",
    }
    assert expected <= RESERVED_APP_NAMES


@pytest.mark.parametrize(
    "tag_name",
    [
        "case_id",
        "ref",
        "serial",
        "parametrize",
        "skip",
        "skipif",
        "xfail",
        "usefixtures",
        "filterwarnings",
        "anyio",
        "timeout",
        "xdist_group",
    ],
    ids=[
        "case_id",
        "ref",
        "serial",
        "parametrize",
        "skip",
        "skipif",
        "xfail",
        "usefixtures",
        "filterwarnings",
        "anyio",
        "timeout",
        "xdist_group",
    ],
)
def test_tag_named_like_reserved_marker_refused(tmp_path: Path, tag_name: str) -> None:
    _write_project(
        tmp_path,
        apps=("shop",),
        automation_yaml=f"name: Demo\ntags:\n  {tag_name}: Not allowed\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "automation.yaml" in message
    assert tag_name in message


def test_resolve_inside_returns_resolved_path_when_contained(tmp_path: Path) -> None:
    base = tmp_path / "project"
    target = base / "suites" / "signoff.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("name: Sign-off\n", encoding="utf-8")

    assert resolve_inside(target, base) == target.resolve()


def test_resolve_inside_refuses_symlink_pointing_outside(tmp_path: Path) -> None:
    base = tmp_path / "project"
    suites_dir = base / "suites"
    suites_dir.mkdir(parents=True)
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: Outside\n", encoding="utf-8")
    link = suites_dir / "escape.yaml"
    try:
        link.symlink_to(outside)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")

    with pytest.raises(ConfigError) as exc_info:
        resolve_inside(link, suites_dir, root=base)

    assert "suites/escape.yaml" in str(exc_info.value)


def test_resolve_inside_refuses_unresolvable_path(tmp_path: Path) -> None:
    base = tmp_path / "project"
    base.mkdir()
    missing = base / "suites" / "missing.yaml"

    with pytest.raises(ConfigError) as exc_info:
        resolve_inside(missing, base)

    assert "suites/missing.yaml" in str(exc_info.value)


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")


def test_load_project_refuses_symlinked_automation_yaml_leaving_project(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: Outside\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    _write_project(project)
    (project / "automation.yaml").unlink()
    _symlink_or_skip(project / "automation.yaml", outside)

    with pytest.raises(ConfigError, match=r"^automation\.yaml:"):
        load_project(project)


def test_load_project_refuses_symlinked_environments_folder_leaving_project(
    tmp_path: Path,
) -> None:
    outside_envs = tmp_path / "outside_envs"
    outside_envs.mkdir()
    (outside_envs / "qa.yaml").write_text(
        "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n",
        encoding="utf-8",
    )
    project = tmp_path / "project"
    (project / "apps" / "shop").mkdir(parents=True)
    (project / "automation.yaml").write_text("name: Demo\n", encoding="utf-8")
    _symlink_or_skip(project / "environments", outside_envs, target_is_directory=True)

    with pytest.raises(ConfigError, match=r"^environments:"):
        load_project(project)


def test_load_project_refuses_symlinked_environment_file_leaving_project(tmp_path: Path) -> None:
    outside = tmp_path / "outside_qa.yaml"
    outside.write_text(
        "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n",
        encoding="utf-8",
    )
    project = tmp_path / "project"
    (project / "apps" / "shop").mkdir(parents=True)
    (project / "automation.yaml").write_text("name: Demo\n", encoding="utf-8")
    (project / "environments").mkdir()
    _symlink_or_skip(project / "environments" / "qa.yaml", outside)

    with pytest.raises(ConfigError, match=r"^environments/qa\.yaml:"):
        load_project(project)


def test_load_yaml_oserror_raises_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "automation.yaml"
    target.write_text("name: Demo\n", encoding="utf-8")

    def _fail_read(self: Path) -> bytes:
        del self
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_bytes", _fail_read)

    with pytest.raises(ConfigError, match=r"^automation\.yaml: cannot be read$"):
        load_yaml(target, tmp_path)


def test_duplicate_timestamp_key_refused_with_location(tmp_path: Path) -> None:
    target = tmp_path / "dates.yaml"
    target.write_text("2026-12-16: first\n2026-12-16: second\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_yaml(target, tmp_path)

    assert str(exc_info.value) == "dates.yaml, line 2, column 1: a key is given twice"


def test_validate_single_line_text_accepts_trimmed_within_limit() -> None:
    assert validate_single_line_text("  Hello  ", label="title", max_len=10) == "Hello"


@pytest.mark.parametrize(
    "bad_value",
    [
        123,
        None,
        "",
        "   ",
        "line1\nline2",
        "line1\rline2",
        "x" * 11,
        " " * 10 + "ok",
    ],
    ids=[
        "int",
        "none",
        "empty",
        "blank",
        "newline",
        "carriage-return",
        "over-max-len",
        "padded-over-max-len",
    ],
)
def test_validate_single_line_text_rejects_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValueError, match="title"):
        validate_single_line_text(bad_value, label="title", max_len=10)


def test_environment_declared_secrets_deduplicates_in_order() -> None:
    env = EnvironmentConfig(
        apps={
            "shop": AppEnvironment(secrets=("SHARED_KEY", "SHOP_TOKEN")),
            "wms": AppEnvironment(secrets=("WMS_KEY", "SHARED_KEY")),
        }
    )

    assert env.declared_secrets == ("SHARED_KEY", "SHOP_TOKEN", "WMS_KEY")
    assert isinstance(env.declared_secrets, tuple)
    assert EnvironmentConfig().declared_secrets == ()


@pytest.mark.parametrize(
    ("production", "expected"),
    [(True, ["A-2", "A-3"]), (False, [])],
    ids=["production", "not-production"],
)
def test_production_refusals_lists_cases_not_tagged_read_only_once(
    production: bool, expected: list[str]
) -> None:
    environment = EnvironmentConfig(production=production)
    cases = [("A-1", True), ("A-2", False), ("A-2", False), ("A-3", False)]

    assert production_refusals(environment, cases) == expected


def _browser_settings_project(root: Path, settings_yaml: str) -> Path:
    return _write_project(
        root,
        apps=("shop",),
        automation_yaml=f"name: Demo\n{settings_yaml}\n",
        environments={"qa": "apps:\n  shop:\n    ui_url: https://qa.shop.example.com\n"},
    )


@pytest.mark.parametrize("profile", ["Default", "Profile 1", "a" * 64])
def test_my_browser_profile_accepts_browser_profile_folder_names(
    tmp_path: Path, profile: str
) -> None:
    _browser_settings_project(
        tmp_path,
        f"browser_mode: my_browser\nmy_browser: chrome\nmy_browser_profile: '{profile}'",
    )

    settings = load_project(tmp_path).settings

    assert settings.browser_mode == "my_browser"
    assert settings.my_browser == "chrome"
    assert settings.my_browser_profile == profile


@pytest.mark.parametrize(
    "field_yaml",
    [
        "my_browser_profile: '../x'",
        "my_browser_profile: 'a/b'",
        "my_browser_profile: ''",
        f"my_browser_profile: '{'a' * 65}'",
        "my_browser_profile: 1",
        "browser_mode: incognito",
        "session_folder: home",
        "my_browser: firefox",
    ],
    ids=[
        "profile-parent-folder",
        "profile-slash",
        "profile-empty",
        "profile-65-chars",
        "profile-number",
        "browser-mode-unknown",
        "session-folder-unknown",
        "my-browser-unknown",
    ],
)
def test_unknown_browser_settings_refused(tmp_path: Path, field_yaml: str) -> None:
    _browser_settings_project(tmp_path, field_yaml)

    with pytest.raises(ConfigError) as exc_info:
        load_project(tmp_path)

    message = str(exc_info.value)
    assert "automation.yaml" in message
    assert field_yaml.split(":", 1)[0] in message
