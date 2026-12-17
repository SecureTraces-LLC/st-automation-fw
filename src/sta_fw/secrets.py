"""Secrets come from environment variables (or a vault that sets them), never code or config."""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from sta_fw.config import ConfigError

_VARIABLE_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class MissingSecretError(Exception):
    pass


class UndeclaredSecretError(Exception):
    """A secret name the run's environment file does not declare under `secrets:`."""


@dataclass(frozen=True)
class _RunSecrets:
    names: frozenset[str]
    environment_file: str


_run_secrets: _RunSecrets | None = None


def declare_run_secrets(names: Iterable[str], environment_file: str) -> None:
    """From now until `end_run_secrets`, `secret()` reads only `names`: the run masks only the
    values of the names its environment file declares, so any other value would be stored and
    published in clear."""
    global _run_secrets
    _run_secrets = _RunSecrets(frozenset(names), environment_file)


def end_run_secrets() -> None:
    global _run_secrets
    _run_secrets = None


def secret_name_for_message(name: str) -> str:
    """`name` for an error message, or a placeholder when it does not look like a variable name:
    a value passed by mistake must not be echoed."""
    return name if _VARIABLE_NAME_RE.fullmatch(name) is not None else "The requested secret"


class Secret:
    """A secret value that never prints itself, so it stays out of logs, tracebacks and reports."""

    __slots__ = ("_name", "_value")

    def __init__(self, name: str, value: str) -> None:
        self._name = name
        self._value = value

    @property
    def name(self) -> str:
        return self._name

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Secret({self._name}=****)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Secret)
            and other._name == self._name
            and hmac.compare_digest(other._value.encode(), self._value.encode())
        )

    def __hash__(self) -> int:
        return hash(self._name)


def secret(name: str) -> Secret:
    run = _run_secrets
    if run is not None and name not in run.names:
        raise UndeclaredSecretError(
            f"{secret_name_for_message(name)} is not declared under secrets: "
            f"in {run.environment_file}"
        )
    value = os.environ.get(name, "")
    if not value:
        # The message names the variable only; it never echoes a value.
        raise MissingSecretError(f"Environment variable {name} is not set")
    return Secret(name, value)


def read_dotenv(project_root: Path) -> dict[str, str | None]:
    """The project's `.env` as written: no `${...}` expansion, so no value pulls in another."""
    path = project_root / ".env"
    if not path.is_file():
        return {}
    try:
        return dict(dotenv_values(path, interpolate=False, encoding="utf-8"))
    except UnicodeDecodeError:
        raise ConfigError(".env: not UTF-8 text (save it as UTF-8)") from None
    except OSError:
        raise ConfigError(".env: cannot be read") from None


def secret_values(
    names: Iterable[str],
    project_root: Path,
    environ: Mapping[str, str] = os.environ,
    dotenv: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    requested = list(names)
    if not requested:
        return {}
    dotenv_map: Mapping[str, str | None] | None = dotenv
    values: dict[str, str] = {}
    for name in requested:
        env_val = environ.get(name, "")
        if env_val:
            values[name] = env_val
            continue
        if dotenv_map is None:
            dotenv_map = read_dotenv(project_root)
        dot_val = dotenv_map.get(name)
        if dot_val:
            values[name] = dot_val
    return values


def missing_secrets(
    names: Iterable[str],
    project_root: Path,
    environ: Mapping[str, str] = os.environ,
    dotenv: Mapping[str, str | None] | None = None,
) -> list[str]:
    requested = list(dict.fromkeys(names))
    found = secret_values(requested, project_root, environ=environ, dotenv=dotenv)
    return [name for name in requested if name not in found]
