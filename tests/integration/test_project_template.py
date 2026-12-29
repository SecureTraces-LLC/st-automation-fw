from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import tomllib
from collections.abc import Callable
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

import pytest

from sta_fw import __version__, cli
from sta_fw.catalogue import child_environment
from sta_fw.config import load_project

pytestmark = pytest.mark.integration
_REPO = Path(__file__).resolve().parents[2]
_PACKAGE_FILES = ("pyproject.toml", "README.md", "LICENSE")


def _pytest(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-B", "-m", "pytest", "-q", *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_new_project_can_use_a_local_framework_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "st-automation-fw"
    (checkout / "src" / "sta_fw").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    assert (
        cli.main(
            [
                "new-project",
                "shop-tests",
                "--project",
                str(tmp_path),
                "--framework-path",
                "st-automation-fw",
            ]
        )
        == 0
    )

    metadata = tomllib.loads((tmp_path / "shop-tests" / "pyproject.toml").read_text("utf-8"))
    assert metadata["project"]["dependencies"] == [f"st-automation-fw=={__version__}"]
    assert metadata["tool"]["uv"]["sources"]["st-automation-fw"] == {
        "path": "../st-automation-fw",
        "editable": True,
    }


def test_new_project_refuses_a_framework_path_that_is_no_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "elsewhere").mkdir()

    code = cli.main(
        ["new-project", "shop-tests", "--project", str(tmp_path), "--framework-path", "elsewhere"]
    )

    assert code != 0
    assert "The framework path is not a framework checkout" in capsys.readouterr().err
    assert not (tmp_path / "shop-tests" / "pyproject.toml").exists()


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


def test_new_project_creates_collectable_and_runnable_example(tmp_path: Path) -> None:
    project = tmp_path / "Client's Café #1"
    project.mkdir()

    assert cli.main(["new-project", project.name, "--project", str(tmp_path)]) == 0

    assert load_project(project).settings.name == project.name
    metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["name"] == "client-s-caf-1-cases"
    assert metadata["project"]["dependencies"] == [f"st-automation-fw=={__version__}"]
    assert metadata["tool"]["uv"]["sources"]["st-automation-fw"] == {
        "git": "https://github.com/SecureTraces-LLC/st-automation-fw",
        "tag": f"v{__version__}",
    }
    assert (project / ".python-version").read_text(encoding="utf-8").strip() == "3.15"
    assert (project / ".env.example").is_file()
    assert (project / "start.cmd").is_file()
    assert (project / "start.sh").is_file()
    assert (project / "AGENTS.md").is_file()
    guide = files("sta_fw").joinpath("template", "docs", "guide.md")
    assert (project / "docs/guide.md").read_bytes() == guide.read_bytes()
    running = files("sta_fw").joinpath("template", "docs", "running.md")
    assert (project / "docs/running.md").read_bytes() == running.read_bytes()
    assert sorted(file.name for file in (project / ".agents").iterdir()) == [
        "AGENTS.md",
        "agent.start.md",
        "handoff.md",
    ]
    assert not (project / "uv.lock").exists()

    collected = _pytest(project, "--collect-only")
    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert "2 tests collected" in collected.stdout

    ran = _run_sample_cases(project, lambda: _pytest(project))
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "2 passed" in ran.stdout
    assert not (project / ".pytest_cache").exists()


def _run_sample_cases(
    project: Path, run: Callable[[], subprocess.CompletedProcess[str]]
) -> subprocess.CompletedProcess[str]:
    """Runs the template's sample cases against its example site served on a free local port."""
    handler = partial(_QuietStaticHandler, directory=project / "apps/example_api/site")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            environment = project / "environments/qa.yaml"
            yaml = environment.read_text(encoding="utf-8")
            configured = yaml.replace(":8000", f":{server.server_port}")
            environment.write_text(configured, encoding="utf-8")
            return run()
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("as_file", [False, True], ids=["non-empty-folder", "existing-file"])
def test_new_project_leaves_existing_content_untouched(tmp_path: Path, as_file: bool) -> None:
    destination = tmp_path / "existing"
    original = destination
    if not as_file:
        destination.mkdir()
        original = destination / ".hidden"
    original.write_text("existing content", encoding="utf-8")

    assert cli.main(["new-project", str(destination)]) == 2

    assert original.read_text(encoding="utf-8") == "existing content"
    assert sorted(tmp_path.rglob("*")) == sorted({destination, original})


@pytest.mark.parametrize("existing_parent", [False, True], ids=["new-parents", "existing-parent"])
def test_failed_new_project_removes_every_folder_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_parent: bool
) -> None:
    parent = tmp_path / "clients"
    if existing_parent:
        parent.mkdir()
    destination = parent / "nested" / "project"

    def failing_copy(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", failing_copy)

    assert cli.main(["new-project", str(destination)]) == 2

    assert sorted(tmp_path.rglob("*")) == ([parent] if existing_parent else [])


def _git(git: str, cwd: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        [git, *args],
        cwd=cwd,
        env={**child_environment(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _framework_copy(destination: Path) -> Path:
    """The files of this checkout that build the framework package, copied to `destination`."""
    shutil.copytree(
        _REPO / "src", destination / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    for filename in _PACKAGE_FILES:
        shutil.copyfile(_REPO / filename, destination / filename)
    return destination


def _uv_environment(tmp_path: Path) -> dict[str, str]:
    return {
        **child_environment(),
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(tmp_path / "uv cache")),
        # The sample cases refuse a work folder inside a Git repository, and the default one sits
        # in the system temporary folder, which can be inside one (a home folder under Git).
        "STA_FW_WORK_FOLDER": str(tmp_path / "work"),
        "STA_FW_OUTPUT_FOLDER": str(tmp_path / "output"),
    }


def _missing_from_cache(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether an offline uv command failed only because the uv cache lacks a download."""
    return result.returncode != 0 and "found in the cache" in result.stderr


def _offline_uv(
    uv: str, project: Path, environment: dict[str, str], command: str, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [uv, command, "--offline", "--no-python-downloads", "--python", sys.executable, *args],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_new_project_locks_and_runs_on_a_local_framework_checkout(tmp_path: Path) -> None:
    # How new projects get the framework during development, step by step as the README says.
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("Locking a new project requires uv on PATH")
    _framework_copy(tmp_path / "st-automation-fw")
    project = tmp_path / "shop-tests"
    arguments = ["new-project", "../shop-tests", "--project", str(tmp_path / "st-automation-fw")]
    assert cli.main([*arguments, "--framework-path", "."]) == 0
    offline_uv = partial(
        _offline_uv,
        uv,
        project,
        _uv_environment(tmp_path),
    )

    result = offline_uv("lock")
    if _missing_from_cache(result):
        pytest.skip("Registry dependencies of the framework are missing from the uv cache")
    assert result.returncode == 0, result.stdout + result.stderr
    lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    (framework,) = (entry for entry in lock["package"] if entry["name"] == "st-automation-fw")
    assert framework["version"] == __version__
    assert framework["source"] == {"editable": "../st-automation-fw"}

    synced = offline_uv("sync", "--locked")
    if _missing_from_cache(synced):
        pytest.skip("The project locked, but registry wheels are missing from the cache")
    assert synced.returncode == 0, synced.stdout + synced.stderr
    ran = _run_sample_cases(
        project,
        lambda: offline_uv("run", "--locked", "--no-sync", "pytest", "-q"),
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "2 passed" in ran.stdout


def test_template_resolves_framework_from_local_git_tag_offline(tmp_path: Path) -> None:
    git, uv = shutil.which("git"), shutil.which("uv")
    if git is None or uv is None:
        pytest.skip("Resolving a local Git release requires Git and uv on PATH")

    repo = _framework_copy(tmp_path / "local framework")
    _git(git, repo, "init", "--quiet")
    _git(git, repo, "add", "src", *_PACKAGE_FILES)
    _git(
        git,
        repo,
        "-c",
        "user.name=Template test",
        "-c",
        "user.email=template@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "Package the test release",
    )
    tag = f"v{__version__}"
    _git(git, repo, "tag", tag)
    commit = _git(git, repo, "rev-parse", tag)

    project = tmp_path / "project"
    assert cli.main(["new-project", str(project)]) == 0
    config = project / "pyproject.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "https://github.com/SecureTraces-LLC/st-automation-fw", repo.as_uri()
        ),
        encoding="utf-8",
    )
    offline_uv = partial(
        _offline_uv,
        uv,
        project,
        {
            **_uv_environment(tmp_path),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )

    result = offline_uv("lock")
    if _missing_from_cache(result):
        assert commit in result.stderr, result.stderr
        pytest.skip("The local Git tag resolved, but registry dependencies are missing from cache")
    assert result.returncode == 0, result.stdout + result.stderr
    lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    (framework,) = (entry for entry in lock["package"] if entry["name"] == "st-automation-fw")
    assert framework["version"] == __version__
    assert framework["source"]["git"].endswith(f"#{commit}")

    # What a client gets from the release: the locked install, and the sample cases passing on it.
    synced = offline_uv("sync", "--locked")
    if _missing_from_cache(synced):
        pytest.skip("The project locked, but registry wheels are missing from the cache")
    assert synced.returncode == 0, synced.stdout + synced.stderr
    ran = _run_sample_cases(
        project,
        lambda: offline_uv("run", "--locked", "--no-sync", "pytest", "-q"),
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "2 passed" in ran.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX symbolic links")
@pytest.mark.parametrize("nested", [False, True], ids=["destination", "ancestor"])
def test_new_project_refuses_linked_paths(tmp_path: Path, nested: bool) -> None:
    target = tmp_path / "empty"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    destination = link / "child" / "project" if nested else link

    assert cli.main(["new-project", str(destination)]) == 2

    assert link.is_symlink()
    assert not list(target.iterdir())


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires a native Windows directory junction")
@pytest.mark.parametrize("nested", [False, True], ids=["destination", "ancestor"])
def test_new_project_refuses_windows_junctions(tmp_path: Path, nested: bool) -> None:
    target = tmp_path / "empty"
    target.mkdir()
    link = tmp_path / "junction"
    result = subprocess.run(  # noqa: S603
        [os.environ["COMSPEC"], "/d", "/c", "mklink", "/j", str(link), str(target)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert link.is_junction()

    assert cli.main(["new-project", str(link / "child" if nested else link)]) == 2

    assert not list(target.iterdir())


def test_new_project_uses_distinct_distribution_name(tmp_path: Path) -> None:
    target = tmp_path / "pytest"
    assert cli.main(["new-project", str(target)]) == 0

    config = tomllib.loads((target / "pyproject.toml").read_text())
    assert config["project"]["name"] == "pytest-cases"
    assert load_project(target).settings.name == "pytest"


def test_template_agents_link_to_the_guide_for_app_assertions(tmp_path: Path) -> None:
    target = tmp_path / "project"
    assert cli.main(["new-project", str(target)]) == 0

    guide = (target / "docs/guide.md").read_text(encoding="utf-8")
    assert "app.expect(locator)" in guide
    assert "Playwright's `expect`" not in guide

    for filename, guide_path in (
        ("AGENTS.md", "docs/guide.md"),
        (".agents/AGENTS.md", "../docs/guide.md"),
        (".agents/agent.start.md", "../docs/guide.md"),
    ):
        guidance = (target / filename).read_text(encoding="utf-8")
        assert f"]({guide_path})" in guidance


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX directory renames and symlinks")
def test_new_project_does_not_follow_a_parent_swapped_during_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    outside = tmp_path / "outside"
    parent.mkdir()
    outside.mkdir()
    original_mkdir = os.mkdir
    swapped = False

    def swap_and_mkdir(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        nonlocal swapped
        if not swapped and os.path.basename(os.fsdecode(path)) == "new-project":
            parent.rename(tmp_path / "original parent")
            parent.symlink_to(outside, target_is_directory=True)
            swapped = True
        original_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", swap_and_mkdir)

    assert cli.main(["new-project", str(parent / "new-project")]) == 2

    assert swapped
    assert not list(outside.iterdir())
