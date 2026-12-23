"""Output and work folder resolution, expansion and safety checks."""

from __future__ import annotations

import ctypes
import ntpath
import os
import posixpath
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Literal

from sta_fw.config import ConfigError, Project
from sta_fw.database import DatabaseError, database_owner, database_path, owner_clash_message
from sta_fw.files import is_link_or_reparse
from sta_fw.secrets import read_dotenv

FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
FOLDERID_LOCAL_APPDATA = "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}"
FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"

_DRIVE_REMOTE = 4
_MAX_FOLDER_NAME_LEN = 60
_SAFE_FOLDER_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-+")
_ENV_VAR_RE = re.compile(r"\$\{([^}]*)\}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MOUNT_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_ONEDRIVE_ENV_VARS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_NETWORK_FS_TYPES = frozenset({"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{n}" for n in range(1, 10)),
        *(f"LPT{n}" for n in range(1, 10)),
    }
)

type KnownFolderLookup = Callable[[str], Path | str | None]
type DriveTypeLookup = Callable[[str], int | None]
type PathResolver = Callable[[Path], PurePath]
type FolderTarget = Literal["output", "work", "both"]


@dataclass(frozen=True)
class FolderProblem:
    blocks: FolderTarget
    message: str

    @property
    def blocks_output(self) -> bool:
        return self.blocks in ("output", "both")

    @property
    def blocks_work(self) -> bool:
        return self.blocks in ("work", "both")


def work_folder_message(problems: Iterable[FolderProblem]) -> str | None:
    """Why the work folder cannot be used, from the problems that block it, or None."""
    blocking = [problem.message for problem in problems if problem.blocks_work]
    return "The work folder cannot be used: " + "; ".join(blocking) if blocking else None


@dataclass(frozen=True)
class Folders:
    output_root: Path
    output: Path
    work: Path
    # The exact project name; the work folder's database must belong to it.
    project_name: str | None = None


def safe_folder_name(name: str) -> str:
    cleaned = _SAFE_FOLDER_DISALLOWED_RE.sub("-", name)
    cleaned = _MULTI_DASH_RE.sub("-", cleaned)
    cleaned = cleaned.strip(".- ")
    cleaned = cleaned[:_MAX_FOLDER_NAME_LEN].rstrip(".- ")
    if not cleaned:
        return "project"
    stem, dot, rest = cleaned.partition(".")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{stem}_{dot}{rest}"[:_MAX_FOLDER_NAME_LEN].rstrip(".- ")
    return cleaned


class _Guid(ctypes.Structure):
    _fields_ = (
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    )


def _windows_known_folder(folder_id: str) -> Path | None:
    if sys.platform == "win32":
        guid = _Guid.from_buffer_copy(uuid.UUID(folder_id).bytes_le)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        sh_get = shell32.SHGetKnownFolderPath
        sh_get.argtypes = [
            ctypes.POINTER(_Guid),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sh_get.restype = ctypes.c_long
        co_free = ole32.CoTaskMemFree
        co_free.argtypes = [ctypes.c_void_p]
        co_free.restype = None

        path_ptr = ctypes.c_void_p()
        hr: int = sh_get(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
        try:
            if hr != 0 or not path_ptr.value:
                return None
            value = ctypes.wstring_at(path_ptr.value)
            return Path(value) if value else None
        finally:
            if path_ptr.value:
                co_free(path_ptr)
    return None


def _windows_drive_type(root_path: str) -> int | None:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_drive_type = kernel32.GetDriveTypeW
        get_drive_type.argtypes = [ctypes.c_wchar_p]
        get_drive_type.restype = ctypes.c_uint32
        return int(get_drive_type(root_path))
    return None


def _call_known_folder(folder_id: str, lookup: KnownFolderLookup | None) -> Path | None:
    fn = _windows_known_folder if lookup is None else lookup
    try:
        result = fn(folder_id)
    except OSError:
        return None
    if result is None:
        return None
    if isinstance(result, Path):
        return result
    return Path(result) if result else None


def _variable(environ: Mapping[str, str], name: str, platform: str) -> str:
    value = environ.get(name, "")
    if value or platform != "win32":
        return value
    # Windows variable names ignore case, but a copy of os.environ holds them in upper case.
    folded = name.upper()
    return next((val for key, val in environ.items() if key.upper() == folded and val), "")


def _home_folder(platform: str, environ: Mapping[str, str]) -> Path:
    keys = ("USERPROFILE", "HOME") if platform == "win32" else ("HOME",)
    for key in keys:
        raw = _variable(environ, key, platform)
        if raw:
            return Path(raw)
    raise ConfigError(f"Cannot determine home folder: {keys[0]} is not set")


def _read_xdg_documents_dir(home: Path, environ: Mapping[str, str]) -> Path | None:
    config_home_raw = environ.get("XDG_CONFIG_HOME", "").strip()
    config_home = Path(config_home_raw) if config_home_raw else home / ".config"
    user_dirs = config_home / "user-dirs.dirs"
    if not user_dirs.is_file():
        return None
    try:
        text = user_dirs.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        if not sep or key.strip() != "XDG_DOCUMENTS_DIR":
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        if not val:
            return None
        if val == "$HOME":
            return home
        if val.startswith("$HOME/"):
            return home / val.removeprefix("$HOME/")
        return Path(val)
    return None


def documents_folder(
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    known_folder: KnownFolderLookup | None = None,
) -> Path:
    if platform == "win32":
        known = _call_known_folder(FOLDERID_DOCUMENTS, known_folder)
        if known is not None:
            return known
        return _home_folder(platform, environ) / "Documents"
    home = _home_folder(platform, environ)
    if platform == "darwin":
        return home / "Documents"
    xdg_docs = _read_xdg_documents_dir(home, environ)
    return xdg_docs if xdg_docs is not None else home / "Documents"


def downloads_folder(
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    known_folder: KnownFolderLookup | None = None,
) -> Path:
    """Where a shared run's zip goes: the folder people attach files from."""
    if platform == "win32":
        known = _call_known_folder(FOLDERID_DOWNLOADS, known_folder)
        if known is not None:
            return known
    return _home_folder(platform, environ) / "Downloads"


def local_app_data_folder(
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    known_folder: KnownFolderLookup | None = None,
) -> Path:
    if platform == "win32":
        configured = _variable(environ, "LOCALAPPDATA", platform)
        if configured:
            return Path(configured)
        known = _call_known_folder(FOLDERID_LOCAL_APPDATA, known_folder)
        if known is None:
            raise ConfigError("Cannot determine local app data folder: LOCALAPPDATA is not set")
        return known
    home = _home_folder(platform, environ)
    if platform == "darwin":
        return home / "Library" / "Application Support"
    state_home = environ.get("XDG_STATE_HOME", "")
    return Path(state_home) if state_home else home / ".local" / "state"


def _is_absolute_folder(expanded: str, path: Path, platform: str) -> bool:
    if path.is_absolute():
        return True
    if platform == "win32":
        return PureWindowsPath(expanded).is_absolute()
    return PurePosixPath(path.as_posix()).is_absolute()


def _require_absolute_folder(expanded: str, path: Path, platform: str) -> Path:
    if not expanded or not _is_absolute_folder(expanded, path, platform):
        raise ConfigError("Folder path must be an absolute path")
    return path


def expand_folder(
    value: str,
    environ: Mapping[str, str] = os.environ,
    *,
    platform: str = sys.platform,
) -> Path:
    def _replace_var(match: re.Match[str]) -> str:
        name = match.group(1)
        if _ENV_NAME_RE.fullmatch(name) is None:
            # Fixed text: a shell-style `${NAME:-fallback}` may carry a private path.
            raise ConfigError("Folder path has a ${...} that is not a plain variable name")
        val = _variable(environ, name, platform)
        if not val:
            raise ConfigError(f"Environment variable {name} is not set")
        return val

    if value == "~":
        expanded = str(_home_folder(platform, environ))
    elif value.startswith(("~/", "~\\")):
        home = str(_home_folder(platform, environ))
        rest = _ENV_VAR_RE.sub(_replace_var, value[1:])
        expanded = home.rstrip("/\\") + rest
    else:
        expanded = _ENV_VAR_RE.sub(_replace_var, value)

    return _require_absolute_folder(expanded, Path(expanded), platform)


def resolve_folders(
    project: Project,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    dotenv: Mapping[str, str | None] | None = None,
    known_folder: KnownFolderLookup | None = None,
) -> Folders:
    dotenv_map: Mapping[str, str | None] = read_dotenv(project.root) if dotenv is None else dotenv

    safe_name = safe_folder_name(project.settings.name)

    def _pick(env_key: str, yaml_value: str | None, default_fn: Callable[[], Path]) -> Path:
        env_val = _variable(environ, env_key, platform)
        if env_val:
            return expand_folder(env_val, environ, platform=platform)
        dot_val = dotenv_map.get(env_key)
        if dot_val:
            return expand_folder(dot_val, environ, platform=platform)
        if yaml_value is not None:
            return expand_folder(yaml_value, environ, platform=platform)
        default_path = default_fn()
        return _require_absolute_folder(str(default_path), default_path, platform)

    def _default_output() -> Path:
        docs = documents_folder(platform=platform, environ=environ, known_folder=known_folder)
        return docs / "sta-fw"

    def _default_work() -> Path:
        base = local_app_data_folder(platform=platform, environ=environ, known_folder=known_folder)
        return base / "sta-fw" / safe_name

    output_root = _canonical_folder(
        _pick("STA_FW_OUTPUT_FOLDER", project.settings.output_folder, _default_output), platform
    )
    work = _canonical_folder(
        _pick("STA_FW_WORK_FOLDER", project.settings.work_folder, _default_work), platform
    )
    return Folders(
        output_root=output_root,
        output=output_root / safe_name,
        work=work,
        project_name=project.settings.name,
    )


def _canonical_folder(path: Path, platform: str) -> Path:
    """The folder's real path, with every link and junction above it resolved.

    Link checks then start at this folder, so a link in the user's own layout above it (macOS
    `/tmp`, a linked `/home`, a moved profile) is followed once here and never refused. A folder
    that does not exist yet resolves through its nearest existing parent.
    """
    if platform != sys.platform or _is_unc_path(str(path)):
        # Another platform's path cannot be resolved here; resolving a UNC path asks the server,
        # which stalls when it is offline.
        return path
    try:
        # Not strict: the missing part below the nearest existing folder is kept as written.
        return path.resolve()
    except OSError, RuntimeError:
        return path


def _is_unc_path(raw: str) -> bool:
    if raw.upper().startswith(("\\\\?\\UNC\\", "//?/UNC/")):
        return True
    if raw.startswith(("\\\\?\\", "//?/")):
        return False
    return raw.startswith(("\\\\", "//"))


def _strip_windows_extended_prefix(raw: str) -> str:
    if raw.startswith(("\\\\?\\", "//?/")):
        return raw[4:]
    return raw


def _default_resolve_windows_path(path: Path) -> PurePath:
    raw = str(path)
    if _is_unc_path(raw):
        # Resolving a UNC path asks the server, which stalls when it is offline.
        return PureWindowsPath(ntpath.normpath(raw))
    if sys.platform == "win32":
        try:
            return path.resolve()
        except OSError, RuntimeError:
            return path
    return PureWindowsPath(ntpath.normpath(raw))


def _is_windows_network_path(raw: str, drive_type: DriveTypeLookup | None) -> bool:
    if _is_unc_path(raw):
        return True
    stripped = _strip_windows_extended_prefix(raw)
    lookup = _windows_drive_type if drive_type is None else drive_type
    drive_root = PureWindowsPath(stripped).anchor or stripped
    return lookup(drive_root) == _DRIVE_REMOTE


def _normalize_for_compare(path: Path, platform: str) -> PurePath:
    raw = str(path)
    if platform == "win32":
        if sys.platform != "win32" and not PureWindowsPath(raw).is_absolute():
            return path.resolve()
        return _default_resolve_windows_path(path)
    if sys.platform == "win32" and not path.drive and path.as_posix().startswith("/"):
        return PurePosixPath(posixpath.normpath(path.as_posix()))
    return path.resolve()


def _nearest_existing_ancestor(path: Path) -> Path | None:
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _is_inside_git_repo(path: Path, platform: str) -> bool:
    raw = str(path)
    if _is_unc_path(raw):
        return False
    if platform == "win32" and sys.platform != "win32" and PureWindowsPath(raw).is_absolute():
        return False
    if (
        platform != "win32"
        and sys.platform == "win32"
        and not path.drive
        and path.as_posix().startswith("/")
    ):
        return False
    try:
        resolved = path.resolve()
    except OSError, RuntimeError:
        return False
    current = _nearest_existing_ancestor(resolved)
    while current is not None:
        try:
            if current.is_dir() and _is_git_marker(current / ".git"):
                return True
        except OSError:
            pass
        parent = current.parent
        if parent == current:
            break
        current = parent
    return False


def _is_git_marker(marker: Path) -> bool:
    # Only what git itself accepts counts, so a stray empty `.git` folder does not.
    try:
        if marker.is_dir():
            return (marker / "HEAD").is_file()
        if marker.is_file():
            with marker.open("rb") as handle:
                return handle.read(8) == b"gitdir: "
    except OSError:
        return False
    return False


def is_same_or_inside(child: Path, parent: Path, platform: str = sys.platform) -> bool:
    return _is_same_or_inside(child, parent, platform)


def _is_same_or_inside(child: Path, parent: Path, platform: str) -> bool:
    child_norm = _normalize_for_compare(child, platform)
    parent_norm = _normalize_for_compare(parent, platform)
    if platform == "win32":
        child_parts = tuple(part.casefold() for part in child_norm.parts)
        parent_parts = tuple(part.casefold() for part in parent_norm.parts)
    else:
        child_parts = child_norm.parts
        parent_parts = parent_norm.parts
    return (
        len(child_parts) >= len(parent_parts) and child_parts[: len(parent_parts)] == parent_parts
    )


def _unescape_mount_path(raw: str) -> str:
    return _MOUNT_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def linux_mount_points() -> set[Path]:
    # mountinfo includes same-device bind mounts, which st_dev and is_mount can miss.
    lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
    return {
        Path(_unescape_mount_path(fields[4]))
        for line in lines.splitlines()
        if len(fields := line.split()) >= 6
    }


def _linux_mount_fs_type(work: Path, platform: str, mounts: str | None) -> str | None:
    if mounts is None:
        mounts_path = Path("/proc/mounts")
        try:
            mounts_text = mounts_path.read_text(encoding="utf-8")
        except OSError:
            return None
    else:
        mounts_text = mounts

    work_norm = _normalize_for_compare(work, platform)
    work_posix = PurePosixPath(work_norm.as_posix())
    best_len = -1
    best_fs: str | None = None
    for raw_line in mounts_text.splitlines():
        fields = raw_line.split()
        if len(fields) < 3:
            continue
        mount_point = PurePosixPath(posixpath.normpath(_unescape_mount_path(fields[1])))
        if work_posix == mount_point or work_posix.is_relative_to(mount_point):
            depth = len(mount_point.parts)
            # `>=`: a later mount on the same point shadows the earlier one.
            if depth >= best_len:
                best_len = depth
                best_fs = fields[2]
    return best_fs


def is_in_onedrive(
    path: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
) -> bool:
    return any(
        _is_same_or_inside(path, Path(raw), platform)
        for var_name in _ONEDRIVE_ENV_VARS
        if (raw := _variable(environ, var_name, platform))
    )


def _network_share_fs(
    path: Path,
    *,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
) -> str | None:
    if platform == "win32":
        raw = str(path)
        if _is_unc_path(raw):
            resolved_raw = raw
        else:
            resolver = _default_resolve_windows_path if resolve_path is None else resolve_path
            resolved_raw = str(resolver(path))
        return "" if _is_windows_network_path(resolved_raw, drive_type) else None
    if platform.startswith("linux"):
        fs_type = _linux_mount_fs_type(path, platform, mounts)
        return fs_type if fs_type in _NETWORK_FS_TYPES else None
    return None


def is_on_network_share(
    path: Path,
    *,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
) -> bool:
    return (
        _network_share_fs(
            path,
            platform=platform,
            mounts=mounts,
            drive_type=drive_type,
            resolve_path=resolve_path,
        )
        is not None
    )


def folder_problems(
    folders: Folders,
    project_root: Path,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
    *,
    check_database_owner: bool = True,
) -> list[FolderProblem]:
    problems: list[FolderProblem] = []

    if check_database_owner and folders.project_name is not None:
        owner = None
        try:
            owner = database_owner(database_path(folders.work))
        except DatabaseError as exc:
            problems.append(FolderProblem("work", str(exc)))
        except sqlite3.Error, OSError:
            pass
        if owner is not None and owner != folders.project_name:
            problems.append(
                FolderProblem(
                    "work",
                    owner_clash_message(
                        owner, folders.project_name, what="The work folder's database"
                    ),
                )
            )

    try:
        if is_link_or_reparse((folders.work / "runs").lstat()):
            problems.append(FolderProblem("work", "Work runs folder must not be a link"))
    except FileNotFoundError:
        pass
    except OSError:
        problems.append(FolderProblem("work", "Work runs folder could not be checked"))

    if is_in_onedrive(folders.work, environ=environ, platform=platform):
        problems.append(
            FolderProblem(
                blocks="work",
                message="Work folder must not be inside a OneDrive folder",
            )
        )

    network_fs = _network_share_fs(
        folders.work,
        platform=platform,
        mounts=mounts,
        drive_type=drive_type,
        resolve_path=resolve_path,
    )
    if network_fs is not None:
        detail = f" ({network_fs})" if network_fs else ""
        problems.append(
            FolderProblem(
                blocks="work",
                message=f"Work folder must not be on a network share{detail}",
            )
        )

    output_paths = (folders.output_root, folders.output)
    if any(_is_same_or_inside(folders.work, path, platform) for path in output_paths) or any(
        _is_same_or_inside(path, folders.work, platform) for path in output_paths
    ):
        problems.append(
            FolderProblem(
                blocks="both",
                message="Work and output folders must not overlap",
            )
        )

    if _is_same_or_inside(folders.work, project_root, platform):
        problems.append(
            FolderProblem(
                blocks="work",
                message="Work folder must not be inside the project folder",
            )
        )
    elif _is_inside_git_repo(folders.work, platform):
        problems.append(
            FolderProblem(
                blocks="work",
                message="Work folder must not be inside a git repository",
            )
        )

    if any(_is_same_or_inside(path, project_root, platform) for path in output_paths):
        problems.append(
            FolderProblem(
                blocks="output",
                message="Output folder must not be inside the project folder",
            )
        )
    elif any(_is_inside_git_repo(path, platform) for path in output_paths):
        problems.append(
            FolderProblem(
                blocks="output",
                message="Output folder must not be inside a git repository",
            )
        )

    return problems
