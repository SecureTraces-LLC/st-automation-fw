from __future__ import annotations

import sys
from pathlib import Path

import pytest

from sta_fw.config import ConfigError, EnvironmentConfig, Project, ProjectSettings
from sta_fw.database import database_path, ensure_database
from sta_fw.folders import (
    FOLDERID_DOCUMENTS,
    FOLDERID_LOCAL_APPDATA,
    FolderProblem,
    Folders,
    _default_resolve_windows_path,
    _normalize_for_compare,
    _windows_drive_type,
    _windows_known_folder,
    documents_folder,
    expand_folder,
    folder_problems,
    local_app_data_folder,
    resolve_folders,
    safe_folder_name,
)


def _make_project(
    root: Path,
    *,
    name: str = "Acme Rollout",
    output_folder: str | None = None,
    work_folder: str | None = None,
) -> Project:
    settings = ProjectSettings(
        name=name,
        output_folder=output_folder,
        work_folder=work_folder,
    )
    return Project(
        root=root,
        settings=settings,
        environments={"qa": EnvironmentConfig()},
        apps=(),
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme Rollout", "Acme-Rollout"),
        ("a/b\\c:d*e", "a-b-c-d-e"),
        ("  ..--hello---world--..  ", "hello-world"),
        ("CON", "CON_"),
        ("con", "con_"),
        ("nul", "nul_"),
        ("COM1", "COM1_"),
        ("lpt9", "lpt9_"),
        ("CON.txt", "CON_.txt"),
        ("", "project"),
        ("   ...---   ", "project"),
        ("a" * 100, "a" * 60),
    ],
    ids=[
        "spaces",
        "slashes-and-specials",
        "trim-and-collapse",
        "win-con-upper",
        "win-con-lower",
        "win-nul",
        "win-com1",
        "win-lpt9",
        "win-con-with-ext",
        "empty",
        "only-punctuation",
        "over-60-chars",
    ],
)
def test_safe_folder_name(raw: str, expected: str) -> None:
    assert safe_folder_name(raw) == expected


def test_windows_documents_from_known_folder_and_local_app_data_from_environment() -> None:
    seen_ids: list[str] = []

    def lookup(folder_id: str) -> Path | None:
        seen_ids.append(folder_id)
        if folder_id == FOLDERID_DOCUMENTS:
            return Path(r"C:\Users\alice\OneDrive\Documents")
        if folder_id == FOLDERID_LOCAL_APPDATA:
            return Path(r"C:\Users\alice\AppData\Local")
        return None

    env = {
        "USERPROFILE": r"C:\Users\alice",
        "LOCALAPPDATA": r"C:\Fallback\Local",
    }

    assert documents_folder("win32", env, known_folder=lookup) == Path(
        r"C:\Users\alice\OneDrive\Documents"
    )
    assert local_app_data_folder("win32", env, known_folder=lookup) == Path(r"C:\Fallback\Local")
    assert seen_ids == [FOLDERID_DOCUMENTS]

    no_local = {"USERPROFILE": r"C:\Users\alice"}
    assert local_app_data_folder("win32", no_local, known_folder=lookup) == Path(
        r"C:\Users\alice\AppData\Local"
    )
    assert seen_ids == [FOLDERID_DOCUMENTS, FOLDERID_LOCAL_APPDATA]


def test_windows_known_folder_failure_falls_back_to_environment() -> None:
    def failing(_folder_id: str) -> Path | None:
        return None

    def raising(_folder_id: str) -> Path | None:
        raise OSError("COM failure")

    env = {
        "USERPROFILE": r"C:\Users\alice",
        "LOCALAPPDATA": r"C:\Users\alice\AppData\Local",
    }

    expected_docs = Path(r"C:\Users\alice") / "Documents"
    assert documents_folder("win32", env, known_folder=failing) == expected_docs
    assert documents_folder("win32", env, known_folder=raising) == expected_docs
    assert local_app_data_folder("win32", env, known_folder=failing) == Path(
        r"C:\Users\alice\AppData\Local"
    )


def test_darwin_default_folders() -> None:
    env = {"HOME": "/Users/alice"}

    assert documents_folder("darwin", env) == Path("/Users/alice/Documents")
    assert local_app_data_folder("darwin", env) == Path("/Users/alice/Library/Application Support")


def test_linux_default_folders_without_xdg(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home)}

    assert documents_folder("linux", env) == home / "Documents"
    assert local_app_data_folder("linux", env) == home / ".local" / "state"


def test_linux_default_folders_with_xdg(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = tmp_path / "xdg_config"
    state = tmp_path / "xdg_state"
    cfg.mkdir(parents=True)
    (cfg / "user-dirs.dirs").write_text(
        '# comment\nXDG_DOCUMENTS_DIR="$HOME/MyDocs"\n',
        encoding="utf-8",
    )
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(cfg),
        "XDG_STATE_HOME": str(state),
    }

    assert documents_folder("linux", env) == home / "MyDocs"
    assert local_app_data_folder("linux", env) == state


def test_linux_user_dirs_default_config_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = home / ".config"
    cfg.mkdir(parents=True)
    (cfg / "user-dirs.dirs").write_text(
        'XDG_DOCUMENTS_DIR="$HOME/TeamDocs"\n',
        encoding="utf-8",
    )

    assert documents_folder("linux", {"HOME": str(home)}) == home / "TeamDocs"


def test_expand_folder_expands_tilde_and_braced_vars_only(tmp_path: Path) -> None:
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "ORG": "acme",
        "TEAM": "qa",
    }

    assert expand_folder("~/runs", env) == tmp_path / "runs"
    assert expand_folder("${HOME}/${ORG}/${TEAM}", env) == tmp_path / "acme" / "qa"
    assert expand_folder("${HOME}/$ORG/%TEAM%", env) == tmp_path / "$ORG" / "%TEAM%"


def test_expand_folder_refuses_unset_or_empty_var_naming_it(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="ONEDRIVE_ROOT"):
        expand_folder("${ONEDRIVE_ROOT}/runs", {"HOME": str(tmp_path)})

    with pytest.raises(ConfigError, match="ONEDRIVE_ROOT"):
        expand_folder("${ONEDRIVE_ROOT}/runs", {"HOME": str(tmp_path), "ONEDRIVE_ROOT": ""})


@pytest.mark.parametrize(
    "relative_value",
    ["relative/path", "./work", "../work", "$HOME/runs", ""],
    ids=["plain-relative", "dot-slash", "dot-dot", "unbraced-var-relative", "empty"],
)
def test_expand_folder_refuses_relative_result(tmp_path: Path, relative_value: str) -> None:
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    with pytest.raises(ConfigError, match="absolute"):
        expand_folder(relative_value, env)


def test_resolve_folders_precedence_env_over_dotenv_over_yaml_over_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    base_env = {"HOME": str(home)}

    yaml_out = tmp_path / "yaml_out"
    yaml_work = tmp_path / "yaml_work"
    dotenv_out = tmp_path / "dotenv_out"
    dotenv_work = tmp_path / "dotenv_work"
    proc_out = tmp_path / "proc_out"
    proc_work = tmp_path / "proc_work"

    # 1. Defaults (no yaml keys, no .env, no env vars)
    proj_default = _make_project(repo, name="Acme Rollout")
    folders_default = resolve_folders(proj_default, environ=base_env, platform="linux")
    assert folders_default.output_root == home / "Documents" / "sta-fw"
    assert folders_default.output == home / "Documents" / "sta-fw" / "Acme-Rollout"
    assert folders_default.work == home / ".local" / "state" / "sta-fw" / "Acme-Rollout"

    # 2. automation.yaml beats defaults
    proj_yaml = _make_project(
        repo,
        name="Acme Rollout",
        output_folder=str(yaml_out),
        work_folder=str(yaml_work),
    )
    folders_yaml = resolve_folders(proj_yaml, environ=base_env, platform="linux")
    assert folders_yaml.output_root == yaml_out
    assert folders_yaml.output == yaml_out / "Acme-Rollout"
    assert folders_yaml.work == yaml_work

    # 3. .env beats automation.yaml
    (repo / ".env").write_text(
        f"STA_FW_OUTPUT_FOLDER='{dotenv_out}'\nSTA_FW_WORK_FOLDER='{dotenv_work}'\n",
        encoding="utf-8",
    )
    folders_dotenv = resolve_folders(proj_yaml, environ=base_env, platform="linux")
    assert folders_dotenv.output_root == dotenv_out
    assert folders_dotenv.output == dotenv_out / "Acme-Rollout"
    assert folders_dotenv.work == dotenv_work

    # 4. Process environment beats .env
    proc_env = {
        **base_env,
        "STA_FW_OUTPUT_FOLDER": str(proc_out),
        "STA_FW_WORK_FOLDER": str(proc_work),
    }
    folders_proc = resolve_folders(proj_yaml, environ=proc_env, platform="linux")
    assert folders_proc.output_root == proc_out
    assert folders_proc.output == proc_out / "Acme-Rollout"
    assert folders_proc.work == proc_work


def test_folder_problems_clean_setup_reports_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir()
    out_root.mkdir()
    work.mkdir()
    folders = Folders(output_root=out_root, output=out_root / "demo", work=work)

    problems = folder_problems(
        folders,
        repo,
        environ={"OneDrive": str(tmp_path / "OneDrive")},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )

    assert problems == []


@pytest.mark.parametrize(
    "var_name",
    ["OneDrive", "OneDriveCommercial", "OneDriveConsumer"],
    ids=["OneDrive", "OneDriveCommercial", "OneDriveConsumer"],
)
def test_folder_problems_detects_onedrive_case_insensitive_on_windows(var_name: str) -> None:
    folders = Folders(
        output_root=Path(r"C:\Users\Alice\Documents\sta-fw"),
        output=Path(r"C:\Users\Alice\Documents\sta-fw\demo"),
        work=Path(r"C:\Users\Alice\OneDrive\sta-fw\demo"),
    )

    problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={var_name: r"c:\users\alice\onedrive"},
        platform="win32",
        drive_type=lambda _root: 3,
    )

    assert any(p.blocks == "work" and "OneDrive" in p.message for p in problems)


def test_folder_problems_detects_windows_unc_and_remote_drive() -> None:
    unc_folders = Folders(
        output_root=Path(r"C:\Out"),
        output=Path(r"C:\Out\demo"),
        work=Path(r"\\fileserver\share\work"),
    )
    unc_problems = folder_problems(
        unc_folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=lambda _root: 3,
    )
    assert any(p.blocks == "work" and "network share" in p.message.lower() for p in unc_problems)

    mapped_folders = Folders(
        output_root=Path(r"C:\Out"),
        output=Path(r"C:\Out\demo"),
        work=Path(r"Z:\work"),
    )
    seen_roots: list[str] = []

    def fake_drive_type(root: str) -> int:
        seen_roots.append(root)
        return 4

    mapped_problems = folder_problems(
        mapped_folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=fake_drive_type,
    )
    assert seen_roots == ["Z:\\"]
    assert any(p.blocks == "work" and "network share" in p.message.lower() for p in mapped_problems)


def test_folder_problems_windows_resolves_junction_before_network_checks() -> None:
    junction_work = Path(r"C:\Users\alice\work_junction")
    folders = Folders(
        output_root=Path(r"C:\Out"),
        output=Path(r"C:\Out\demo"),
        work=junction_work,
    )

    unc_problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=lambda _root: 3,
        resolve_path=lambda _path: Path(r"\\fileserver\share\work"),
    )
    assert len(unc_problems) == 1
    assert unc_problems[0].blocks == "work"
    assert "network share" in unc_problems[0].message.lower()

    extended_unc_problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=lambda _root: 3,
        resolve_path=lambda _path: Path(r"\\?\UNC\fileserver\share\work"),
    )
    assert len(extended_unc_problems) == 1
    assert extended_unc_problems[0].blocks == "work"
    assert "network share" in extended_unc_problems[0].message.lower()

    mapped_problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=lambda root: 4 if root == "Z:\\" else 3,
        resolve_path=lambda _path: Path(r"Z:\work"),
    )
    assert len(mapped_problems) == 1
    assert mapped_problems[0].blocks == "work"
    assert "network share" in mapped_problems[0].message.lower()

    local_extended_problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={},
        platform="win32",
        drive_type=lambda root: 3 if root == "C:\\" else 4,
        resolve_path=lambda _path: Path(r"\\?\C:\local\work"),
    )
    assert local_extended_problems == []


@pytest.mark.parametrize(
    ("work_path", "expect_problem"),
    [
        ("/mnt/cifs/work", True),
        ("/mnt/nfs4/work", True),
        ("/mnt/cifs/local/work", False),
        ("/mnt/c/Users/alice/work", False),
        ("/mnt/shares/work", True),
    ],
    ids=[
        "cifs-share",
        "nfs4-share",
        "local-under-cifs-longest-wins",
        "wsl-9p-allowed",
        "later-mount-on-same-point-wins",
    ],
)
def test_folder_problems_linux_mounts(work_path: str, expect_problem: bool) -> None:
    mounts = (
        "/dev/sda1 / ext4 rw 0 0\n"
        "//srv/share /mnt/cifs cifs rw 0 0\n"
        "/dev/sdb1 /mnt/cifs/local ext4 rw 0 0\n"
        "srv:/export /mnt/nfs4 nfs4 rw 0 0\n"
        "C:\\ /mnt/c 9p rw 0 0\n"
        "auto.shares /mnt/shares autofs rw 0 0\n"
        "srv:/shares /mnt/shares nfs4 rw 0 0\n"
    )
    folders = Folders(
        output_root=Path("/home/alice/out"),
        output=Path("/home/alice/out/demo"),
        work=Path(work_path),
    )

    problems = folder_problems(
        folders,
        Path("/home/alice/repo"),
        environ={},
        platform="linux",
        mounts=mounts,
    )

    assert bool(problems) is expect_problem


def test_folder_problems_overlap_between_work_output_and_project_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir()
    out_root.mkdir()
    work.mkdir()

    # Work inside output
    p1 = folder_problems(
        Folders(output_root=out_root, output=out_root / "demo", work=out_root / "demo" / "work"),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(p1) == 1
    assert isinstance(p1[0], FolderProblem)
    assert p1[0].blocks == "both"
    assert p1[0].blocks_output is True
    assert p1[0].blocks_work is True
    assert "output" in p1[0].message.lower()

    # Work equal to output root
    p_eq = folder_problems(
        Folders(output_root=out_root, output=out_root / "demo", work=out_root),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(p_eq) == 1
    assert p_eq[0].blocks == "both"
    assert p_eq[0].blocks_output is True
    assert p_eq[0].blocks_work is True

    # Output inside work
    p2 = folder_problems(
        Folders(output_root=work / "out", output=work / "out" / "demo", work=work),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(p2) == 1
    assert p2[0].blocks == "both"
    assert p2[0].blocks_output is True
    assert p2[0].blocks_work is True
    assert "work" in p2[0].message.lower()

    # Work inside project root
    p3 = folder_problems(
        Folders(output_root=out_root, output=out_root / "demo", work=repo / ".work"),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(p3) == 1
    assert p3[0].blocks == "work"
    assert p3[0].blocks_work is True
    assert p3[0].blocks_output is False
    assert "project" in p3[0].message.lower()

    # Output inside project root
    p4 = folder_problems(
        Folders(output_root=repo / "reports", output=repo / "reports" / "demo", work=work),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(p4) == 1
    assert p4[0].blocks == "output"
    assert p4[0].blocks_output is True
    assert p4[0].blocks_work is False
    assert "project" in p4[0].message.lower()


def test_folder_problems_ignores_empty_git_folder(tmp_path: Path) -> None:
    repo = tmp_path / "project"
    stray = tmp_path / "stray"
    repo.mkdir()
    (stray / ".git").mkdir(parents=True)
    folders = Folders(output_root=stray / "out", output=stray / "out" / "demo", work=stray / "work")

    problems = folder_problems(
        folders, repo, environ={}, platform="linux", mounts="/dev/sda1 / ext4 rw 0 0\n"
    )

    assert not [p for p in problems if "git" in p.message.lower()]


@pytest.mark.parametrize("git_kind", ["dir", "file"], ids=["git-dir", "git-worktree-file"])
def test_folder_problems_refuses_folders_inside_any_git_repo(
    tmp_path: Path,
    git_kind: str,
) -> None:
    repo = tmp_path / "project"
    sibling = tmp_path / "sibling_repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir()
    sibling.mkdir()
    out_root.mkdir()
    work.mkdir()
    if git_kind == "dir":
        (sibling / ".git").mkdir()
        (sibling / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    else:
        (sibling / ".git").write_text("gitdir: ../main/.git/worktrees/sibling\n", encoding="utf-8")

    # Non-existent nested paths are checked from their nearest existing ancestor.
    work_in_sibling = folder_problems(
        Folders(
            output_root=out_root,
            output=out_root / "demo",
            work=sibling / "nested" / "missing" / "work",
        ),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(work_in_sibling) == 1
    assert work_in_sibling[0].blocks == "work"
    assert "git" in work_in_sibling[0].message.lower()

    output_in_sibling = folder_problems(
        Folders(
            output_root=sibling / "nested" / "out",
            output=sibling / "nested" / "out" / "demo",
            work=work,
        ),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(output_in_sibling) == 1
    assert output_in_sibling[0].blocks == "output"
    assert "git" in output_in_sibling[0].message.lower()

    # Traversal into the sibling repo is caught after resolving the path.
    outside = tmp_path / "outside"
    outside.mkdir()
    traversed = folder_problems(
        Folders(
            output_root=out_root,
            output=out_root / "demo",
            work=outside / ".." / "sibling_repo" / "nested" / "work",
        ),
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(traversed) == 1
    assert traversed[0].blocks == "work"
    assert "git" in traversed[0].message.lower()


def test_dotenv_folder_override_is_not_interpolated_by_dotenv(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("STA_FW_WORK_FOLDER=${MISSING_WORK_ROOT}/work\n", encoding="utf-8")
    project = _make_project(repo)

    with pytest.raises(ConfigError, match="MISSING_WORK_ROOT"):
        resolve_folders(project, environ={"HOME": str(tmp_path)}, platform="linux")


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="calls the Windows shell and kernel APIs")
def test_real_windows_known_folders_and_drive_type() -> None:
    documents = _windows_known_folder(FOLDERID_DOCUMENTS)
    local = _windows_known_folder(FOLDERID_LOCAL_APPDATA)

    assert documents is not None
    assert documents.is_absolute()
    assert documents.is_dir()
    assert local is not None
    assert local.is_absolute()
    assert local.is_dir()
    assert _windows_known_folder("{00000000-0000-0000-0000-000000000000}") is None
    fixed_drive = 3
    assert _windows_drive_type(Path(sys.executable).anchor) == fixed_drive


def test_expand_folder_refuses_a_placeholder_that_is_not_a_name_without_echoing_it() -> None:
    with pytest.raises(ConfigError) as exc_info:
        expand_folder("${RUN_ROOT:-/srv/private-fallback}/runs", {"HOME": "/home/alice"})

    assert "private-fallback" not in str(exc_info.value)
    assert "plain variable name" in str(exc_info.value)


def test_tilde_on_linux_uses_home_only() -> None:
    with pytest.raises(ConfigError, match="HOME is not set"):
        expand_folder("~/runs", {"USERPROFILE": r"C:\Users\alice"}, platform="linux")

    assert expand_folder("~/runs", {"USERPROFILE": r"C:\Users\alice"}, platform="win32") == Path(
        r"C:\Users\alice/runs"
    )


def test_expand_folder_keeps_braced_text_inside_home_literal() -> None:
    linux_home = "/home/user_${id}"
    assert expand_folder("~", {"HOME": linux_home, "id": "EXPANDED"}, platform="linux") == Path(
        linux_home
    )
    assert expand_folder(
        "~/runs/${TEAM}",
        {"HOME": linux_home, "TEAM": "qa"},
        platform="linux",
    ) == Path("/home/user_${id}/runs/qa")
    assert expand_folder("~/runs", {"HOME": linux_home}, platform="linux") == Path(
        "/home/user_${id}/runs"
    )

    win_home = r"C:\Users\u_${id}"
    assert expand_folder(
        r"~\runs\${TEAM}",
        {"USERPROFILE": win_home, "id": "EXPANDED", "TEAM": "qa"},
        platform="win32",
    ) == Path(r"C:\Users\u_${id}\runs\qa")


def test_resolve_folders_checks_default_folders_without_expanding_vars(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home_${id}"
    home.mkdir()
    project = _make_project(repo, name="Acme Rollout")

    folders = resolve_folders(
        project,
        environ={"HOME": str(home), "id": "EXPANDED"},
        platform="linux",
    )
    assert folders.output_root == home / "Documents" / "sta-fw"
    assert folders.output == home / "Documents" / "sta-fw" / "Acme-Rollout"
    assert folders.work == home / ".local" / "state" / "sta-fw" / "Acme-Rollout"

    with pytest.raises(ConfigError, match="absolute"):
        resolve_folders(
            project,
            environ={"HOME": str(home), "XDG_STATE_HOME": "relative/state"},
            platform="linux",
        )


def test_work_runs_link_blocks_writes(tmp_path: Path) -> None:
    work, outside, output = (tmp_path / name for name in ("work", "outside", "output"))
    work.mkdir()
    outside.mkdir()
    try:
        (work / "runs").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if sys.platform != "win32" or exc.winerror not in {5, 1314}:
            raise
        pytest.skip("Creating symlinks requires Developer Mode or elevation")
    folders = Folders(output, output / "Demo", work)
    assert any(problem.blocks_work for problem in folder_problems(folders, tmp_path / "project"))


def _owner_problems(
    tmp_path: Path, project_name: str | None, *, check_database_owner: bool = True
) -> list[str]:
    folders = Folders(
        output_root=tmp_path / "out",
        output=tmp_path / "out" / "Acme-QA",
        work=tmp_path / "work",
        project_name=project_name,
    )
    problems = folder_problems(
        folders,
        tmp_path / "project",
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
        check_database_owner=check_database_owner,
    )
    return [f"{problem.blocks}: {problem.message}" for problem in problems]


@pytest.mark.parametrize(
    ("recorded", "opened", "expected"),
    [
        (None, "Acme QA", []),
        ("Acme QA", "Acme QA", []),
        (
            "Acme QA",
            "Acme-QA",
            [
                "work: The work folder's database belongs to project 'Acme QA', not 'Acme-QA'; "
                "rename the project, or set work_folder and output_folder for one of them"
            ],
        ),
        (
            "Acme QA",
            "acme qa",
            [
                "work: The work folder's database belongs to project 'Acme QA', not 'acme qa'; "
                "rename the project, or set work_folder and output_folder for one of them"
            ],
        ),
    ],
    ids=["unclaimed", "same-name", "punctuation", "case"],
)
def test_folder_problems_names_a_database_owned_by_another_project(
    tmp_path: Path, recorded: str | None, opened: str, expected: list[str]
) -> None:
    db_path = database_path(tmp_path / "work")
    ensure_database(db_path, project_name=recorded)
    before = db_path.read_bytes()

    assert _owner_problems(tmp_path, opened) == expected
    assert db_path.read_bytes() == before


def test_folder_problems_skips_the_owner_check_when_asked_or_without_a_database(
    tmp_path: Path,
) -> None:
    assert _owner_problems(tmp_path, "Acme-QA") == []
    assert not (tmp_path / "work").exists()
    ensure_database(database_path(tmp_path / "work"), project_name="Acme QA")

    assert _owner_problems(tmp_path, "Acme-QA", check_database_owner=False) == []
    assert _owner_problems(tmp_path, None) == []


def test_resolve_folders_carries_the_exact_project_name(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project", name="Acme QA")

    folders = resolve_folders(
        project,
        environ={
            "STA_FW_OUTPUT_FOLDER": str(tmp_path / "out"),
            "STA_FW_WORK_FOLDER": str(tmp_path / "work"),
        },
        dotenv={},
    )

    assert folders.project_name == "Acme QA"
    assert folders.output == tmp_path / "out" / "Acme-QA"


@pytest.mark.parametrize("stored_as", ["ONEDRIVE", "onedrive"], ids=["upper-case", "lower-case"])
def test_folder_problems_finds_onedrive_under_any_name_case_on_windows(stored_as: str) -> None:
    # A copy of os.environ on Windows holds every name in upper case.
    folders = Folders(
        output_root=Path(r"C:\Users\Alice\Documents\sta-fw"),
        output=Path(r"C:\Users\Alice\Documents\sta-fw\demo"),
        work=Path(r"C:\Users\Alice\OneDrive\sta-fw\demo"),
    )

    problems = folder_problems(
        folders,
        Path(r"C:\Repos\demo"),
        environ={stored_as: r"C:\Users\Alice\OneDrive"},
        platform="win32",
        drive_type=lambda _root: 3,
    )

    assert any(p.blocks == "work" and "OneDrive" in p.message for p in problems)


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", Path(r"C:\Users\alice\AppData\Local\sta-fw")), ("linux", None)],
    ids=["windows-ignores-case", "posix-keeps-case"],
)
def test_expand_folder_reads_a_variable_named_in_another_case_only_on_windows(
    platform: str, expected: Path | None
) -> None:
    environ = {"LOCALAPPDATA": r"C:\Users\alice\AppData\Local"}

    if expected is None:
        with pytest.raises(ConfigError, match="Environment variable LocalAppData is not set"):
            expand_folder("${LocalAppData}\\sta-fw", environ, platform=platform)
    else:
        assert expand_folder("${LocalAppData}\\sta-fw", environ, platform=platform) == expected


def test_windows_compare_keeps_an_unresolvable_path_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same rule as the network-share check: an unresolvable path is compared unresolved.
    def unresolvable(self: Path, strict: bool = False) -> Path:
        raise OSError("the device is not ready")

    monkeypatch.setattr(Path, "resolve", unresolvable)
    monkeypatch.setattr(sys, "platform", "win32")
    path = Path("/work/folder")

    assert _normalize_for_compare(path, "win32") == path
    assert _default_resolve_windows_path(path) == path


def test_windows_compare_never_resolves_a_unc_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_resolve(self: Path, strict: bool = False) -> Path:
        raise AssertionError("a UNC path is never resolved")

    monkeypatch.setattr(Path, "resolve", must_not_resolve)
    assert str(_normalize_for_compare(Path("//server/share/work/../x"), "win32")) == (
        "\\\\server\\share\\x"
    )


def _linked_folder(tmp_path: Path) -> tuple[Path, Path]:
    (real := tmp_path / "real").mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")
    return real, linked


def test_resolve_folders_gives_the_real_path_through_a_linked_parent(tmp_path: Path) -> None:
    # As macOS /tmp -> /private/tmp or a linked /home: the user's layout, followed once here.
    real, linked = _linked_folder(tmp_path)
    (tmp_path / "repo").mkdir()
    environ = {
        "STA_FW_WORK_FOLDER": str(linked / "work"),
        "STA_FW_OUTPUT_FOLDER": str(linked / "output"),
    }

    folders = resolve_folders(_make_project(tmp_path / "repo"), environ=environ, dotenv={})

    assert folders.work == real / "work"
    assert folders.output_root == real / "output"
    assert folders.output == real / "output" / "Acme-Rollout"
    assert not (real / "work").exists()


def test_resolve_folders_follows_a_work_folder_that_is_itself_a_link(tmp_path: Path) -> None:
    real, linked = _linked_folder(tmp_path)
    (tmp_path / "repo").mkdir()
    environ = {"STA_FW_WORK_FOLDER": str(linked), "STA_FW_OUTPUT_FOLDER": str(tmp_path / "out")}

    folders = resolve_folders(_make_project(tmp_path / "repo"), environ=environ, dotenv={})

    assert folders.work == real


def test_resolve_folders_leaves_another_platforms_paths_alone(tmp_path: Path) -> None:
    other = "win32" if sys.platform != "win32" else "linux"
    raw = "C:\\Work\\sta" if other == "win32" else "/srv/work"
    environ = {"STA_FW_WORK_FOLDER": raw, "STA_FW_OUTPUT_FOLDER": raw + "-out"}
    (tmp_path / "repo").mkdir()

    folders = resolve_folders(
        _make_project(tmp_path / "repo"), environ=environ, platform=other, dotenv={}
    )

    assert str(folders.work) == str(Path(raw))


def test_resolve_folders_follows_a_dangling_link_to_where_it_points(tmp_path: Path) -> None:
    # A folder created later through the link would land at the target, so that is the folder.
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(tmp_path / "later", target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")
    (tmp_path / "repo").mkdir()
    environ = {"STA_FW_WORK_FOLDER": str(linked / "work"), "STA_FW_OUTPUT_FOLDER": str(tmp_path)}

    folders = resolve_folders(_make_project(tmp_path / "repo"), environ=environ, dotenv={})

    assert folders.work == tmp_path / "later" / "work"
