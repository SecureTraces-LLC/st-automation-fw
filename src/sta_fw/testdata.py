"""Test data loading (data/<env>/<name>.yaml) and per-case seeded Faker instances."""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from faker import Faker

from sta_fw.config import (
    ConfigError,
    Project,
    load_yaml,
    resolve_inside,
    validate_plain_name,
)

MAX_SEED = 2**32 - 1
_SEED_RE = re.compile(r"[0-9]+")
_RNG = random.SystemRandom()


def parse_seed(raw: object) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        value = raw
    elif isinstance(raw, str) and _SEED_RE.fullmatch(raw) is not None:
        value = int(raw)
    else:
        raise ValueError(f"--seed must be an integer from 0 to {MAX_SEED}")
    if not (0 <= value <= MAX_SEED):
        raise ValueError(f"--seed must be an integer from 0 to {MAX_SEED}")
    return value


def generate_seed() -> int:
    return _RNG.randrange(2**32)


def make_faker(seed: int) -> Faker:
    instance = Faker()
    instance.seed_instance(seed)
    return instance


def load_data(project_root: Path, env_name: str, name: str) -> dict[Any, Any] | list[Any]:
    validate_plain_name(name, label="data name")
    validate_plain_name(env_name, label="environment name")
    rel = f"data/{env_name}/{name}.yaml"
    data_dir = project_root / "data"
    if not data_dir.exists() and not data_dir.is_symlink():
        raise ConfigError(f"{rel}: file not found")
    resolved_data_dir = resolve_inside(data_dir, project_root)
    env_dir = data_dir / env_name
    path = env_dir / f"{name}.yaml"
    if not path.exists() and not path.is_symlink():
        raise ConfigError(f"{rel}: file not found")
    # Confine to data/ (already checked inside the project) and to data/<env>/.
    resolve_inside(path, resolved_data_dir, root=project_root)
    resolved = resolve_inside(path, env_dir, root=project_root)
    return load_yaml(resolved, project_root.resolve(), allow_list=True, rel=rel)


def make_data_loader(
    project: Project | None, env_name: str | None
) -> Callable[[str], dict[Any, Any] | list[Any]]:
    def load(name: str) -> dict[Any, Any] | list[Any]:
        if project is None or env_name is None:
            raise ConfigError("data() needs a project folder with automation.yaml")
        return load_data(project.root, env_name, name)

    return load
