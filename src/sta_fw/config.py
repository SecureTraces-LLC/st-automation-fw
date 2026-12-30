"""Project configuration (automation.yaml and environments/*.yaml)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, overload
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

type BrowserMode = Literal["clean", "sign_in_profile", "my_browser"]
type SessionFolder = Literal["work", "project"]
type MyBrowserChannel = Literal["msedge", "chrome"]

_PLAIN_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
_MAX_PLAIN_NAME_LEN = 40
_MAX_PROJECT_NAME_LEN = 60
_MAX_MEANING_LEN = 200
_DURATION_RE = re.compile(r"([1-9][0-9]*)([smh])")
_SECRET_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")

# The one allowlist of parent environment variables passed into child processes.
CHILD_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "LANG",
    "LC_ALL",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
)

# What a desktop program needs to reach the session's display and message bus.
DESKTOP_SESSION_VARS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
)

# Where Playwright looks for Edge, Chrome and its own browsers; folder names only.
BROWSER_LOCATION_VARS = (
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "HOMEDRIVE",
    "PLAYWRIGHT_BROWSERS_PATH",
    "XDG_CONFIG_HOME",
)

# Passed to child processes as they are, so a secret must never take one of these names.
_RESERVED_SECRET_NAMES = frozenset(
    {
        "PYTHONPATH",
        "LD_PRELOAD",
        *CHILD_ENV_ALLOWLIST,
        *DESKTOP_SESSION_VARS,
        *BROWSER_LOCATION_VARS,
    }
)

FRAMEWORK_MARKERS: frozenset[str] = frozenset({"case_id", "ref", "serial", "timeout"})

PYTEST_BUILTIN_MARKERS: frozenset[str] = frozenset(
    {
        "parametrize",
        "skip",
        "skipif",
        "xfail",
        "usefixtures",
        "filterwarnings",
    }
)

BUNDLED_PLUGIN_MARKERS: frozenset[str] = frozenset({"anyio", "xdist_group"})

RESERVED_MARKER_NAMES: frozenset[str] = (
    FRAMEWORK_MARKERS | PYTEST_BUILTIN_MARKERS | BUNDLED_PLUGIN_MARKERS
)

RESERVED_APP_NAMES: frozenset[str] = frozenset(
    {
        "page",
        "browser",
        "browser_type",
        "context",
        "browser_name",
        "playwright",
        "api",
        "fake",
        "faker",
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
        "capteesys",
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
        "linecomp",
        "platformdirs_isolated",
        "worker_id",
        "testrun_uid",
        "anyio_backend",
        "anyio_backend_name",
        "anyio_backend_options",
        "free_tcp_port",
        "free_tcp_port_factory",
        "free_udp_port",
        "free_udp_port_factory",
    }
)

READ_ONLY_TAG = "read_only"
NO_SCREENSHOTS_TAG = "no_screenshots"

RESERVED_TAGS: dict[str, str] = {
    READ_ONLY_TAG: "Case changes no data and may run against production",
    NO_SCREENSHOTS_TAG: "Do not capture screenshots on failure",
}

DEFAULT_TAGS: dict[str, str] = {
    "smoke": "Quick check of core flows",
    "regression": "Full regression suite",
    "p1": "Priority 1 critical flow",
    "p2": "Priority 2 important flow",
    "p3": "Priority 3 minor flow",
    **RESERVED_TAGS,
}

DEFAULT_REFERENCES: dict[str, str] = {
    "jira": "Jira issue key",
}


# Shown instead of an OSError's text, which can name a folder of the user's.
CONFIG_READ_ERROR = "automation.yaml or an environment file cannot be read"


class ConfigError(Exception):
    pass


def validate_plain_name(value: object, *, label: str = "name") -> str:
    if (
        not isinstance(value, str)
        or not (1 <= len(value) <= _MAX_PLAIN_NAME_LEN)
        or _PLAIN_NAME_RE.fullmatch(value) is None
    ):
        raise ValueError(
            f"{label} must be 1 to 40 lowercase letters, digits or underscores, "
            "starting with a letter"
        )
    return value


def parse_duration(value: object) -> timedelta:
    if isinstance(value, timedelta):
        if value <= timedelta(0):
            raise ValueError("duration must be greater than zero")
        return value
    if not isinstance(value, str):
        raise ValueError("duration must be a string like '60s', '15m' or '4h'")
    match = _DURATION_RE.fullmatch(value)
    if match is None:
        raise ValueError("duration must be a positive integer followed by s, m or h")
    amount = int(match.group(1))
    unit = match.group(2)
    try:
        if unit == "s":
            return timedelta(seconds=amount)
        if unit == "m":
            return timedelta(minutes=amount)
        return timedelta(hours=amount)
    except OverflowError:
        raise ValueError("duration is too large") from None


def validate_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("URL must be a string")
    if not value or any(ch.isspace() for ch in value):
        raise ValueError("URL must not be empty or contain whitespace")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise ValueError("URL is not valid") from None
    if parts.scheme not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("URL must not include credentials")
    if not parts.hostname:
        raise ValueError("URL must include a host")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError("URL has an invalid port") from None
    if parts.query or "?" in value:
        raise ValueError("URL must not include a query")
    if parts.fragment or "#" in value:
        raise ValueError("URL must not include a fragment")
    return value


def validate_secret_name(value: object) -> str:
    if not isinstance(value, str) or _SECRET_NAME_RE.fullmatch(value) is None:
        raise ValueError(
            "secret name must start with an uppercase letter and use only A-Z, 0-9 and _"
        )
    if value in _RESERVED_SECRET_NAMES or value.startswith("STA_FW_"):
        raise ValueError("secret name is reserved")
    return value


def validate_single_line_text(value: object, *, label: str, max_len: int) -> str:
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise ValueError(f"{label} must be a single line of text (1 to {max_len} characters)")
    cleaned = value.strip()
    if not (1 <= len(cleaned) <= max_len) or len(value) > max_len:
        raise ValueError(f"{label} must be 1 to {max_len} characters")
    return cleaned


def _validate_label_map(value: object, *, label: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{label}s must be a mapping of names to meanings")
    result: dict[str, str] = {}
    for raw_key, raw_meaning in value.items():
        key = validate_plain_name(raw_key, label=f"{label} name")
        result[key] = validate_single_line_text(
            raw_meaning, label=f"{label} meaning", max_len=_MAX_MEANING_LEN
        )
    return result


def _default_tags() -> dict[str, str]:
    return dict(DEFAULT_TAGS)


def _default_references() -> dict[str, str]:
    return dict(DEFAULT_REFERENCES)


# A profile folder name inside the browser's user data folder, as Edge and Chrome name them.
_BROWSER_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}")


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    output_folder: StrictStr | None = None
    work_folder: StrictStr | None = None
    parallel_limit: StrictInt = Field(default=4, ge=1, le=32)
    default_environment: str | None = None
    tags: dict[str, str] = Field(default_factory=_default_tags)
    references: dict[str, str] = Field(default_factory=_default_references)
    eventually_within: timedelta = timedelta(seconds=60)
    eventually_every: timedelta = timedelta(seconds=2)
    case_timeout: timedelta = timedelta(minutes=15)
    screenshots_on_failure: StrictBool = True
    allure_report: StrictBool = True
    traces: Literal["failed", "all"] = "failed"
    show_browser: StrictBool = True
    # The dashboard can run a run's failed cases once more, as a run of their own, to spot flaky
    # ones. Off by default: a second run can create an order or ticket twice, or lock an account
    # by trying a wrong password again.
    retry_failed_cases: StrictBool = False
    flash_browser_window: StrictBool = True
    browser_mode: BrowserMode = "clean"
    session_folder: SessionFolder = "work"
    my_browser: MyBrowserChannel = "msedge"
    my_browser_profile: str = "Default"

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> str:
        return validate_single_line_text(value, label="project name", max_len=_MAX_PROJECT_NAME_LEN)

    @field_validator("my_browser_profile", mode="before")
    @classmethod
    def _validate_my_browser_profile(cls, value: object) -> str:
        if not isinstance(value, str) or not _BROWSER_PROFILE_RE.fullmatch(value):
            raise ValueError(
                "my_browser_profile must be a browser profile folder name such as Default or "
                "Profile 1"
            )
        return value

    @field_validator("default_environment", mode="before")
    @classmethod
    def _validate_default_environment(cls, value: object) -> str | None:
        if value is None:
            return None
        return validate_plain_name(value, label="default_environment")

    @field_validator("tags", mode="before")
    @classmethod
    def _validate_tags(cls, value: object) -> dict[str, str]:
        validated = _validate_label_map(value, label="tag")
        for name in validated:
            if name in RESERVED_MARKER_NAMES:
                raise ValueError(f"tag name '{name}' is reserved for a marker")
        for reserved, meaning in RESERVED_TAGS.items():
            validated.setdefault(reserved, meaning)
        return validated

    @field_validator("references", mode="before")
    @classmethod
    def _validate_references(cls, value: object) -> dict[str, str]:
        return _validate_label_map(value, label="reference")

    @field_validator("eventually_within", "eventually_every", "case_timeout", mode="before")
    @classmethod
    def _validate_duration(cls, value: object) -> timedelta:
        return parse_duration(value)

    @model_validator(mode="after")
    def _validate_eventually_bounds(self) -> ProjectSettings:
        if self.eventually_every > self.eventually_within:
            raise ValueError("eventually_every must not be larger than eventually_within")
        return self


class AppEnvironment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ui_url: str | None = None
    api_url: str | None = None
    timeout_ms: StrictInt = Field(default=10_000, ge=1, le=120_000)
    secrets: tuple[str, ...] = ()

    @field_validator("ui_url", "api_url", mode="before")
    @classmethod
    def _validate_url_field(cls, value: object) -> str | None:
        if value is None:
            return None
        return validate_url(value)

    @field_validator("secrets", mode="before")
    @classmethod
    def _validate_secrets(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple):
            raise ValueError("secrets must be a list of secret names")
        result: list[str] = []
        seen: set[str] = set()
        for item in value:
            name = validate_secret_name(item)
            if name in seen:
                raise ValueError("secrets must not contain duplicates")
            seen.add(name)
            result.append(name)
        return tuple(result)


class EnvironmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    production: StrictBool = False
    apps: dict[str, AppEnvironment] = Field(default_factory=dict)

    @field_validator("apps", mode="before")
    @classmethod
    def _validate_apps(cls, value: object) -> object:
        if not isinstance(value, dict):
            raise ValueError("apps must be a mapping")
        for key in value:
            validate_plain_name(key, label="app name")
        return value

    @property
    def declared_secrets(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(secret_name for app in self.apps.values() for secret_name in app.secrets)
        )


def production_refusals(
    environment: EnvironmentConfig, cases: Iterable[tuple[str, bool]]
) -> list[str]:
    """Case ids a run on `environment` refuses, from `(case_id, tagged read_only)` pairs."""
    if not environment.production:
        return []
    return list(dict.fromkeys(case_id for case_id, read_only in cases if not read_only))


@dataclass(frozen=True)
class Project:
    root: Path
    settings: ProjectSettings
    environments: dict[str, EnvironmentConfig]
    apps: tuple[str, ...]

    @property
    def default_environment(self) -> str:
        if self.settings.default_environment is not None:
            return self.settings.default_environment
        return next(iter(self.environments))


class _DuplicateKeyError(yaml.MarkedYAMLError):
    pass


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key given twice in a mapping; otherwise the last silently wins."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        seen: set[object] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                is_duplicate = key in seen
            except TypeError:
                # Unhashable keys are rejected by SafeLoader.construct_mapping below.
                continue
            if is_duplicate:
                raise _DuplicateKeyError(problem_mark=key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def resolve_inside(path: Path, base: Path, *, root: Path | None = None) -> Path:
    label_root = base if root is None else root
    try:
        rel = path.relative_to(label_root).as_posix()
    except ValueError:
        rel = path.name
    try:
        resolved_base = base.resolve(strict=True)
        resolved_path = path.resolve(strict=True)
    except OSError, RuntimeError:
        raise ConfigError(f"{rel}: path cannot be resolved") from None
    if not resolved_path.is_relative_to(resolved_base):
        raise ConfigError(f"{rel}: path leaves the allowed folder")
    return resolved_path


@overload
def load_yaml(
    path: Path, root: Path, *, allow_list: Literal[False] = False, rel: str | None = None
) -> dict[Any, Any]: ...


@overload
def load_yaml(
    path: Path, root: Path, *, allow_list: Literal[True], rel: str | None = None
) -> dict[Any, Any] | list[Any]: ...


def load_yaml(
    path: Path, root: Path, *, allow_list: bool = False, rel: str | None = None
) -> dict[Any, Any] | list[Any]:
    if rel is None:
        rel = path.relative_to(root).as_posix()
    if not path.is_file():
        raise ConfigError(f"{rel}: file not found")
    try:
        raw = path.read_bytes()
    except OSError:
        raise ConfigError(f"{rel}: cannot be read") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{rel}: not UTF-8 text") from None
    try:
        loaded: object = yaml.load(text, Loader=_StrictLoader)  # noqa: S506
    except _DuplicateKeyError as exc:
        mark = exc.problem_mark
        where = f", line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ConfigError(f"{rel}{where}: a key is given twice") from None
    except yaml.YAMLError as exc:
        if isinstance(exc, yaml.MarkedYAMLError):
            mark = exc.problem_mark or exc.context_mark
            if mark is not None:
                # Location only: the offending YAML text may hold a secret.
                raise ConfigError(
                    f"{rel}, line {mark.line + 1}, column {mark.column + 1}: not valid YAML"
                ) from None
        raise ConfigError(f"{rel}: not valid YAML") from None
    except ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError:
        # A typed scalar that fails conversion (`!!int ''`, `!!timestamp bad`) may raise with text.
        raise ConfigError(f"{rel}: not valid YAML") from None
    if loaded is None:
        raise ConfigError(f"{rel}: file is empty")
    if isinstance(loaded, dict):
        return loaded
    if allow_list and isinstance(loaded, list):
        return loaded
    expected = "a mapping or a list" if allow_list else "a mapping"
    raise ConfigError(f"{rel}: top level must be {expected}")


def format_validation_error(rel: str, exc: ValidationError) -> str:
    # Build messages from loc and msg only so pydantic input values never leak into errors.
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err["loc"])
        msg = err["msg"]
        parts.append(f"{rel}: {loc}: {msg}" if loc else f"{rel}: {msg}")
    return "; ".join(parts)


def yaml_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    # Exact suffix: glob ignores case on Windows, so `prod.YAML` would load there only.
    return sorted(
        (
            p
            for p in directory.glob("*.yaml")
            if p.suffix == ".yaml" and (p.is_file() or p.is_symlink())
        ),
        key=lambda p: p.stem,
    )


def load_project_settings(root: Path) -> ProjectSettings:
    automation_path = root / "automation.yaml"
    if not automation_path.exists() and not automation_path.is_symlink():
        raise ConfigError("automation.yaml: file not found")
    resolved_automation = resolve_inside(automation_path, root)
    settings_data = load_yaml(resolved_automation, root, rel="automation.yaml")
    try:
        return ProjectSettings.model_validate(settings_data)
    except ValidationError as exc:
        raise ConfigError(format_validation_error("automation.yaml", exc)) from None


def load_project(root: Path) -> Project:
    settings = load_project_settings(root)

    apps_dir = root / "apps"
    apps_list: list[str] = []
    if apps_dir.is_dir():
        for entry in sorted(apps_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith(("_", ".")):
                continue
            rel = entry.relative_to(root).as_posix()
            try:
                validate_plain_name(entry.name, label="app name")
            except ValueError as exc:
                raise ConfigError(f"{rel}: {exc}") from None
            if entry.name in RESERVED_APP_NAMES:
                raise ConfigError(f"{rel}: app name is taken by a fixture")
            apps_list.append(entry.name)
    apps = tuple(apps_list)

    envs_dir = root / "environments"
    environments: dict[str, EnvironmentConfig] = {}
    if envs_dir.exists() or envs_dir.is_symlink():
        resolved_envs_dir = resolve_inside(envs_dir, root)
        if resolved_envs_dir.is_dir():
            for env_path in yaml_files(envs_dir):
                rel = env_path.relative_to(root).as_posix()
                resolved_env = resolve_inside(env_path, resolved_envs_dir, root=root)
                if not resolved_env.is_file():
                    continue
                env_name = env_path.stem
                try:
                    validate_plain_name(env_name, label="environment name")
                except ValueError as exc:
                    raise ConfigError(f"{rel}: {exc}") from None
                env_data = load_yaml(resolved_env, root, rel=rel)
                try:
                    environments[env_name] = EnvironmentConfig.model_validate(env_data)
                except ValidationError as exc:
                    raise ConfigError(format_validation_error(rel, exc)) from None

    if not environments:
        raise ConfigError("environments: at least one environment file (*.yaml) is required")

    expected_apps = set(apps)
    for env_name, env_cfg in environments.items():
        configured_apps = set(env_cfg.apps)
        missing = sorted(expected_apps - configured_apps)
        if missing:
            names = ", ".join(missing)
            raise ConfigError(
                f"environments/{env_name}.yaml: missing app configuration for: {names}"
            )
        extra = sorted(configured_apps - expected_apps)
        if extra:
            names = ", ".join(extra)
            raise ConfigError(
                f"environments/{env_name}.yaml: unknown app with no folder under apps/: {names}"
            )

    if (
        settings.default_environment is not None
        and settings.default_environment not in environments
    ):
        available = ", ".join(environments)
        raise ConfigError(
            f"automation.yaml: default_environment '{settings.default_environment}' "
            f"does not match any environment ({available})"
        )

    return Project(
        root=root,
        settings=settings,
        environments=environments,
        apps=apps,
    )
