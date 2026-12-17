"""Locate the local tools used to build Allure reports."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from sta_fw.files import FileReadError, read_bytes_bounded

type WhichLookup = Callable[[str], str | None]

BUN_MISSING = "Bun is not installed (needed for Allure reports)"
TESTED_ALLURE_VERSION = "3.34.1"
_VERSION = re.compile(r"([0-9]+)\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")


@dataclass(frozen=True)
class AllureTools:
    bun: Path | None
    cli: Path | None
    allure_detail: str


def bun_install_home(environ: Mapping[str, str], platform: str) -> Path:
    if install := environ.get("BUN_INSTALL"):
        return Path(install).expanduser().absolute()
    home = environ.get("USERPROFILE" if platform == "win32" else "HOME")
    return (Path(home).absolute() if home else Path.home()) / ".bun"


def _bun_executable(
    bun_home: Path, environ: Mapping[str, str], platform: str, which: WhichLookup | None
) -> Path | None:
    name = "bun.exe" if platform == "win32" else "bun"
    path = (
        shutil.which(name, path=environ.get("PATH", os.defpath)) if which is None else which(name)
    )
    if path is not None and Path(path).name.lower() == name:
        return Path(path).absolute()
    installed = bun_home / "bin" / name
    return installed if installed.is_file() and os.access(installed, os.X_OK) else None


def find_allure_tools(
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    which: WhichLookup | None = None,
) -> AllureTools:
    bun_home = bun_install_home(environ, platform)
    bun = _bun_executable(bun_home, environ, platform, which)
    cli = bun_home / "install" / "global" / "node_modules" / "allure" / "cli.js"
    if not cli.is_file():
        return AllureTools(bun, None, "Allure 3 is not installed in Bun's global folder")

    try:
        package = json.loads(read_bytes_bounded(cli.with_name("package.json")))
    except FileReadError, ValueError:
        package = None
    version = package.get("version") if isinstance(package, dict) else None
    match = (
        _VERSION.fullmatch(version) if isinstance(version, str) and len(version) <= 100 else None
    )
    if match is None:
        return AllureTools(bun, None, "Could not determine the Allure version from package.json")
    if match[1] != "3":
        return AllureTools(bun, None, f"Allure {match[0]} (Allure 3 is required)")
    return AllureTools(bun, cli, f"Allure {match[0]}")
