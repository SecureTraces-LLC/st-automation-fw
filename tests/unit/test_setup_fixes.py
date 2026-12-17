from __future__ import annotations

import io
import subprocess
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from queue import Empty
from typing import cast

import pytest

from sta_fw import setup_fixes
from sta_fw.masking import MAX_STORED_CHARS, Masker
from sta_fw.processes import ProcessTree
from sta_fw.setup_checks import CheckResult, InstallFix
from sta_fw.tools import TESTED_ALLURE_VERSION


class _Installer:
    def __init__(self, output: bytes, exit_code: int | None = 0) -> None:
        self.stdout = io.BytesIO(output)
        self.exit_code = exit_code
        self.events: list[str] = []

    def wait(self, timeout: float) -> int:
        self.events.append("wait")
        assert 0 < timeout <= setup_fixes.INSTALL_TIMEOUT_SECONDS
        if self.exit_code is None:
            raise subprocess.TimeoutExpired("fake installer", timeout)
        return self.exit_code

    def kill_tree(self) -> None:
        self.events.append("kill tree")

    def kill_leftovers(self) -> None:
        self.events.append("kill leftovers")

    def close(self, *, close_streams: bool) -> None:
        self.events.append("close")


def test_installer_uses_owned_tree_and_streams_masked_bounded_output(
    installer_project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = f"allure@{TESTED_ALLURE_VERSION}"
    fix = InstallFix("Allure", f"bun install -g {package}", ("bun", "install", "-g", package))
    proxy = "https://proxy-user:proxy-password@localhost:1234"
    monkeypatch.chdir(installer_project_root)
    env = {
        "HOME": str(installer_project_root),
        "PATH": "/test/bin",
        "BUN_INSTALL": "bun-home",
        "HTTPS_PROXY": proxy,
        "NO_PROXY": "localhost",
        "SHOP_PASSWORD": "shop-first\nshop-second",
        "PYTHONPATH": "/untrusted",
        "UV_CACHE_DIR": "/cache",
    }
    installer = _Installer(
        f"<b>progress</b> shop-first\nshop-second {proxy} proxy-password\n".encode()
        + b"x" * MAX_STORED_CHARS
        + b"shop-first\nnext line\n"
        + b"continuing\n" * setup_fixes.INSTALL_OUTPUT_CHARS
    )
    installer_cwds: list[Path] = []

    def start(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> _Installer:
        assert tuple(argv) == fix.argv
        assert cwd != installer_project_root
        assert cwd.is_dir()
        installer_cwds.append(cwd)
        assert env == {
            "HOME": str(installer_project_root),
            "PATH": "/test/bin",
            "PYTHONUTF8": "1",
            "BUN_INSTALL": str(installer_project_root / "bun-home"),
            "HTTPS_PROXY": proxy,
            "NO_PROXY": "localhost",
        }
        installer.events.append("start")
        return installer

    output: list[str] = []

    def emit(text: str) -> None:
        if not output:
            error = setup_fixes.run_install_fix(fix, installer_project_root, output.append)
            assert error is not None
            assert "already running" in error
        output.append(text)

    monkeypatch.setattr(ProcessTree, "start", start)
    monkeypatch.setattr(setup_fixes, "check_allure_tools", lambda *a, **kw: [_missing_tool(fix)])
    assert setup_fixes.run_install_fix(fix, installer_project_root, emit, environ=env) is None
    joined = "".join(output)
    assert joined.startswith("<b>progress</b> ****\n**** **** ****\n")
    assert "next line" in joined
    assert "Installer output truncated" in joined
    assert len(joined) <= setup_fixes.INSTALL_OUTPUT_CHARS
    assert not any(secret in joined for secret in ("shop-first", "shop-second", "proxy-password"))
    assert installer.events == ["start", "wait", "kill leftovers", "close"]
    assert len(installer_cwds) == 1
    assert not installer_cwds[0].exists()


@pytest.mark.parametrize(
    ("exit_code", "message", "cleanup"),
    [(7, "failed with exit code 7", "kill leftovers"), (None, "timed out", "kill tree")],
    ids=["failed", "timed-out"],
)
def test_installer_reports_failure_and_ends_tree(
    installer_project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int | None,
    message: str,
    cleanup: str,
) -> None:
    fix = InstallFix("Bun", "Fake Bun installer", ("fake-installer",))
    installer = _Installer(b"installer started\n", exit_code)
    monkeypatch.setattr(ProcessTree, "start", lambda *_args, **_kw: installer)
    monkeypatch.setattr(setup_fixes, "check_allure_tools", lambda *a, **kw: [_missing_tool(fix)])

    output: list[str] = []
    error = setup_fixes.run_install_fix(
        fix,
        installer_project_root,
        output.append,
        environ={"BUN_INSTALL": str(installer_project_root / "bun")},
    )
    assert error is not None
    assert message in error
    assert output == ["installer started\n"]
    assert installer.events == ["wait", cleanup, "close"]


def test_successful_command_with_missing_tool_reports_failed_verification() -> None:
    fix = InstallFix("Bun", "Fake Bun installer", ("fake-installer",))
    results = [CheckResult("Bun", "warning", "Missing")]

    assert "could not verify Bun" in setup_fixes.install_outcome(fix, None, results)


def _missing_tool(fix: InstallFix) -> CheckResult:
    return CheckResult(fix.tool, "warning", "Missing", install=fix)


@pytest.mark.parametrize("changed", [False, True], ids=["already-installed", "offer-changed"])
def test_install_rechecks_same_offer_before_spawning(
    installer_project_root: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    fix = InstallFix("Bun", "Old offer", ("never-executed",))
    current = (
        _missing_tool(InstallFix("Bun", "New offer", ("also-never-executed",)))
        if changed
        else CheckResult("Bun", "ok", "Installed")
    )
    calls: list[Sequence[str]] = []

    def start(argv: Sequence[str], **_: object) -> _Installer:
        calls.append(argv)
        return _Installer(b"")

    monkeypatch.setattr(ProcessTree, "start", start)
    monkeypatch.setattr(setup_fixes, "check_allure_tools", lambda *a, **kw: [current])
    result = setup_fixes.run_install_fix(
        fix,
        installer_project_root,
        lambda _: None,
        environ={"BUN_INSTALL": str(installer_project_root / "bun")},
    )
    assert not calls
    assert result is not None
    assert "no longer needed" in result


@pytest.mark.parametrize("helper_keeps_output_open", [False, True], ids=["drains", "bounded-drain"])
def test_installer_waits_for_root_before_draining_inherited_output(
    helper_keeps_output_open: bool,
) -> None:
    exited = threading.Event()

    class HeldOutput(io.BytesIO):
        def readline(self, size: int | None = -1) -> bytes:
            assert exited.wait(2), "root wait must happen before output can close"
            return super().readline(size)

    class Installer(_Installer):
        def wait(self, timeout: float) -> int:
            if not helper_keeps_output_open:
                exited.set()
            return super().wait(timeout)

    child = Installer(b"")
    child.stdout = HeldOutput(b"root finished\n")
    output: list[str] = []
    try:
        assert (
            setup_fixes._stream_install(cast(ProcessTree, child), Masker([]), output.append, 0.2)
            == 0
        )
    finally:
        exited.set()
    assert output == ([] if helper_keeps_output_open else ["root finished\n"])
    assert child.events == ["wait", "kill leftovers", "close"]


def test_blocked_output_sink_cannot_delay_killing_installer() -> None:
    sink_entered = threading.Event()
    release_sink = threading.Event()
    killed = threading.Event()

    class Installer(_Installer):
        def wait(self, timeout: float) -> int:
            assert sink_entered.wait(2)
            raise subprocess.TimeoutExpired("fake installer", timeout)

        def kill_tree(self) -> None:
            killed.set()

    def sink(_: str) -> None:
        sink_entered.set()
        release_sink.wait(2)

    child = Installer(b"progress\n", None)

    def supervise() -> None:
        with suppress(subprocess.TimeoutExpired, Empty):
            setup_fixes._stream_install(cast(ProcessTree, child), Masker([]), sink, 0.2)

    supervisor = threading.Thread(target=supervise, daemon=True)
    supervisor.start()
    try:
        assert sink_entered.wait(2)
        assert killed.wait(0.8), "the blocked sink delayed killing the installer"
    finally:
        release_sink.set()
        supervisor.join(3)
