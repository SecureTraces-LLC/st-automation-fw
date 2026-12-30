from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Dialog, Page, expect
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect
from websockets.typing import Origin

from sta_fw.a11y import assert_accessible
from sta_fw.setup_checks import check_allure_tools
from tests.browser_styles import assert_readable_text

pytestmark = [pytest.mark.integration, pytest.mark.browser]

WS_PATH = "/_nicegui_ws/socket.io/?EIO=4&transport=websocket"
POLLING_PATH = "/_nicegui_ws/socket.io/?EIO=4&transport=polling"
_DASHBOARD_TEST_BOOTSTRAP = """
import runpy, sys
from sta_fw.dashboard import app as dashboard
from sta_fw.dashboard import setup_page
from sta_fw.dashboard import sign_in_browser
from sta_fw.dashboard.__main__ import main

def refuse(fix, project_root, emit):
    print(f'Refused installer attempt: {fix.tool}', flush=True)
    return 'Installer refused by the dashboard test launcher'

script = sys.argv.pop(1)
file_opener_script = sys.argv.pop(1)
sign_in_browser_script = sys.argv.pop(1)
if file_opener_script:
    dashboard.open_artifact_file = runpy.run_path(file_opener_script)["open_file"]
if sign_in_browser_script:
    sign_in_browser.SIGN_IN_BROWSER = sign_in_browser.SignInBrowserHolder(
        starter=runpy.run_path(sign_in_browser_script)["start"]
    )
setup_page.run_install_fix = refuse
if script:
    setup_page.run_install_fix = runpy.run_path(script)['install']
main()
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_dashboard_env(
    output_dir: Path,
    work_dir: Path,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "NICEGUI_"))}
    env.pop("DEMO_MISSING_SECRET", None)
    env["STA_FW_OUTPUT_FOLDER"] = str(output_dir)
    env["STA_FW_WORK_FOLDER"] = str(work_dir)
    if extra is not None:
        env.update(extra)
    return env


class _StubHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status = 401 if self.path.startswith("/auth") else 200
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def _local_stub_server() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# A hang guard only: the checks start uv, Playwright, Git and Bun, which alone take seconds but on
# Windows under a full parallel run took over 30.
_CHECKS_DONE_TIMEOUT_MS = 120_000


@contextmanager
def _running_dashboard(
    project_root: Path,
    output_dir: Path,
    work_dir: Path,
    log_path: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
    installer_script: Path | None = None,
    file_opener_script: Path | None = None,
    sign_in_browser_script: Path | None = None,
) -> Iterator[int]:
    with _dashboard_process(
        project_root,
        output_dir,
        work_dir,
        log_path,
        extra_env=extra_env,
        installer_script=installer_script,
        file_opener_script=file_opener_script,
        sign_in_browser_script=sign_in_browser_script,
    ) as (_proc, port):
        yield port


@contextmanager
def _dashboard_process(
    project_root: Path,
    output_dir: Path,
    work_dir: Path,
    log_path: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
    installer_script: Path | None = None,
    file_opener_script: Path | None = None,
    sign_in_browser_script: Path | None = None,
) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """The dashboard's process and port; a test may close it itself."""
    port = _free_port()
    env = _clean_dashboard_env(output_dir, work_dir, extra=extra_env)
    creationflags = 0
    if sys.platform == "win32":
        # Its own group, so a test's Ctrl+Break reaches only the dashboard.
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-c",
                _DASHBOARD_TEST_BOOTSTRAP,
                str(installer_script) if installer_script is not None else "",
                str(file_opener_script) if file_opener_script is not None else "",
                str(sign_in_browser_script) if sign_in_browser_script is not None else "",
                "--project",
                str(project_root),
                "--port",
                str(port),
                "--no-browser",
            ],
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    details = log_path.read_text(encoding="utf-8", errors="replace")
                    raise AssertionError(
                        f"Dashboard exited early with code {proc.returncode}:\n{details}"
                    )
                try:
                    response = httpx.get(f"http://127.0.0.1:{port}/", timeout=1.0)
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.2)
            else:
                details = log_path.read_text(encoding="utf-8", errors="replace")
                raise AssertionError(f"Dashboard did not answer within 30s:\n{details}")
            yield proc, port
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@pytest.fixture(scope="module")
def dashboard_port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    base = tmp_path_factory.mktemp("dashboard")
    project = base / "project"
    output_dir = base / "output"
    work_dir = base / "work"
    (project / "apps" / "shop").mkdir(parents=True)
    (project / "apps" / "down").mkdir(parents=True)
    (project / "environments").mkdir(parents=True)
    closed_port = _free_port()

    with _local_stub_server() as stub_port:
        (project / "automation.yaml").write_text(
            "name: Demo Dashboard Project\nallure_report: true\n",
            encoding="utf-8",
        )
        (project / "environments" / "qa.yaml").write_text(
            "production: false\n"
            "apps:\n"
            "  shop:\n"
            f"    ui_url: http://127.0.0.1:{stub_port}\n"
            f"    api_url: http://127.0.0.1:{stub_port}/auth\n"
            "    secrets: [DEMO_SET_SECRET, DEMO_MISSING_SECRET]\n"
            "  down:\n"
            f"    ui_url: http://127.0.0.1:{closed_port}\n",
            encoding="utf-8",
        )
        with _running_dashboard(
            project,
            output_dir,
            work_dir,
            base / "server.log",
            extra_env={"DEMO_SET_SECRET": "present-test-value"},
        ) as port:
            yield port


def _watch_status(page: Page) -> None:
    page.evaluate(
        """() => {
            window.__statusHistory = [];
            const el = document.querySelector('[role="status"]');
            if (el) {
                const observer = new MutationObserver(() => {
                    window.__statusHistory.push((el.textContent || '').trim());
                });
                observer.observe(el, { childList: true, characterData: true, subtree: true });
            }
        }"""
    )


def _wait_for_recheck_cycle(page: Page) -> None:
    page.wait_for_function(
        """() => {
            const h = window.__statusHistory || [];
            const checkingIdx = h.indexOf('Checking this computer…');
            return checkingIdx !== -1 && h.slice(checkingIdx + 1).some(t => t.includes('checks:'));
        }""",
        timeout=30_000,
    )


def test_setup_page_accessible_initial_and_after_check_again(
    page: Page,
    dashboard_port: int,
) -> None:
    response = page.goto(f"http://127.0.0.1:{dashboard_port}/")
    assert response is not None
    assert "<title>Setup - Demo Dashboard Project</title>" in response.text()

    status = page.get_by_role("status")
    expect(status).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)

    expect(page.get_by_role("heading", level=1, name="Demo Dashboard Project")).to_be_visible()
    expect(page.get_by_role("heading", level=2, name="Setup")).to_be_visible()
    expect(page).to_have_title("Setup - Demo Dashboard Project")
    expect(
        page.get_by_text(
            "Check that this computer is ready. Fix any failed checks before running cases."
        )
    ).to_be_visible()
    assert (
        page.get_by_role("button", name="Check again").evaluate(
            "(button) => getComputedStyle(button).textTransform"
        )
        == "none"
    )
    page.get_by_role("link", name="Setup").click()
    expect(page).to_have_title("Setup - Demo Dashboard Project")
    expect(status).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)
    expect(page.get_by_role("navigation", name="Main")).to_be_visible()
    assert page.locator("main").count() == 1
    assert page.locator("table caption").inner_text().strip() == "Setup checks"
    headers = page.locator('table thead th[scope="col"]')
    assert headers.count() == 4

    expect(page.get_by_text(": reachable", exact=False).first).to_be_visible()
    expect(page.get_by_text(": needs sign-in", exact=False).first).to_be_visible()
    expect(page.get_by_text(": not reachable", exact=False).first).to_be_visible()
    expect(
        page.get_by_text("Set: DEMO_SET_SECRET; missing: DEMO_MISSING_SECRET", exact=True)
    ).to_be_visible()
    # The page has its own place to enter them, so it points there rather than at .env.
    expect(
        page.get_by_text(
            'Enter DEMO_MISSING_SECRET under "Passwords and keys" on this page.', exact=True
        )
    ).to_be_visible()
    expect(page.get_by_text("in the environment or .env", exact=False)).to_have_count(0)

    assert_readable_text(page)
    assert_accessible(page)

    _watch_status(page)
    page.get_by_role("button", name="Check again").click()
    _wait_for_recheck_cycle(page)
    assert_accessible(page)

    page.set_viewport_size({"width": 320, "height": 800})
    assert_accessible(page)


def test_setup_page_open_missing_work_folder_reports_status(
    page: Page,
    dashboard_port: int,
) -> None:
    page.goto(f"http://127.0.0.1:{dashboard_port}/")
    status = page.get_by_role("status")
    expect(status).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)

    page.get_by_role("button", name="Open work folder").click()
    expect(status).to_have_text("This folder will be created on the first run.")


@pytest.mark.parametrize("exit_code", [0, 7], ids=["success", "failure"])
def test_setup_install_confirmation_and_accessible_states(
    page: Page, tmp_path: Path, exit_code: int
) -> None:
    project = tmp_path / "project"
    (project / "apps/shop").mkdir(parents=True)
    (project / "environments").mkdir()
    (project / "automation.yaml").write_text("name: Installer test\n", encoding="utf-8")
    (project / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    secrets: [SHOP_PASSWORD]\n", encoding="utf-8"
    )
    (project / ".env").write_text("SHOP_PASSWORD=fake-browser-password\n", encoding="utf-8")
    fake = tmp_path / "fake_installer.py"
    fake.write_text(
        "from pathlib import Path\n"
        "import sys, time\n"
        "root = Path(__file__).parent\n"
        "print('<b>Started</b> fake-browser-password', flush=True)\n"
        "deadline = time.monotonic() + 30\n"
        "while not (root / 'finish').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.03)\n"
        "if not (root / 'finish').exists():\n"
        "    raise SystemExit(99)\n"
        "if sys.argv[1] == '0':\n"
        "    (root / 'bun-installed').touch()\n"
        "raise SystemExit(int(sys.argv[1]))\n",
        encoding="utf-8",
    )
    dashboard_script = tmp_path / "dashboard.py"
    dashboard_script.write_text(
        "from pathlib import Path\n"
        "import json, sys\n"
        "from sta_fw import setup_fixes\n"
        "from sta_fw.dashboard import setup_page\n"
        "from sta_fw.processes import ProcessTree\n"
        "from sta_fw.setup_checks import check_allure_tools\n"
        "base = Path(__file__).parent\n"
        "start = ProcessTree.start\n"
        "def fake_start(argv, **kwargs):\n"
        "    with (base / 'calls.jsonl').open('a', encoding='utf-8') as calls:\n"
        "        calls.write(json.dumps(argv) + '\\n')\n"
        f"    command = [sys.executable, str(base / 'fake_installer.py'), '{exit_code}']\n"
        "    return start(command, **kwargs)\n"
        "def which(name):\n"
        "    if name == 'unzip' or (base / 'bun-installed').exists():\n"
        "        return str(base / 'tools' / name)\n"
        "def checks(*args, **kwargs):\n"
        "    return check_allure_tools(True, which=which, environ={\n"
        "        'BUN_INSTALL': str(base / 'tools'),\n"
        "    })\n"
        "class InstallerTree:\n"
        "    start = staticmethod(fake_start)\n"
        "setup_fixes.ProcessTree = InstallerTree\n"
        "setup_fixes.check_allure_tools = checks\n"
        "setup_page.run_checks = checks\n"
        "install = setup_fixes.run_install_fix\n",
        encoding="utf-8",
    )
    bun, _ = check_allure_tools(
        True,
        which=lambda name: "/tools/unzip" if name == "unzip" else None,
        environ={"BUN_INSTALL": str(tmp_path / "tools")},
    )
    fix = bun.install
    assert fix is not None
    calls = tmp_path / "calls.jsonl"
    with _running_dashboard(
        project,
        tmp_path / "output",
        tmp_path / "work",
        tmp_path / "server.log",
        installer_script=dashboard_script,
        extra_env={"BUN_INSTALL": str(tmp_path / "tools")},
    ) as port:
        url = f"http://127.0.0.1:{port}/setup"
        page.goto(url)
        button = page.get_by_role("button", name="Fix Bun")
        expect(button).to_be_enabled(timeout=30_000)
        expect(page.get_by_role("button", name="Fix Allure")).to_have_count(0)
        assert_accessible(page)

        button.click()
        confirmation = page.get_by_role("region", name="Install Bun")
        confirm_heading = confirmation.get_by_role("heading", name="Install Bun")
        expect(confirm_heading).to_be_focused()
        expect(confirmation.get_by_text(fix.command, exact=True)).to_be_visible()
        assert not calls.exists()
        assert_accessible(page)

        page.keyboard.press("Tab")
        expect(confirmation.get_by_role("button", name="Cancel")).to_be_focused()
        page.keyboard.press("Enter")
        expect(confirmation).to_be_hidden()
        expect(button).to_be_focused()
        assert not calls.exists()

        other = page.context.new_page()
        other.goto(url)
        other_fix = other.get_by_role("button", name="Fix Bun")
        expect(other_fix).to_be_enabled(timeout=30_000)
        other_fix.click()
        other_panel = other.get_by_role("region", name="Install Bun")
        expect(other_panel).to_be_visible()
        stale = page.context.new_page()
        stale.goto(url)
        stale.get_by_role("button", name="Fix Bun").click()
        stale_panel = stale.get_by_role("region", name="Install Bun")
        expect(stale_panel).to_be_visible()
        page.bring_to_front()
        page.keyboard.press("Enter")
        expect(confirm_heading).to_be_focused()
        page.keyboard.press("Tab")
        page.keyboard.press("Tab")
        expect(confirmation.get_by_role("button", name="Install", exact=True)).to_be_focused()
        page.keyboard.press("Enter")
        try:
            log = page.get_by_role("log", name="Installer output")
            expect(log).to_contain_text("<b>Started</b> ****", timeout=10_000)
            expect(page.get_by_text("Installing Bun…", exact=True)).to_be_visible()
            expect(button).to_be_disabled()
            expect(other_panel.get_by_role("button", name="Install", exact=True)).to_be_disabled()
            other_panel.get_by_role("button", name="Cancel").click()
            expect(other.get_by_role("button", name="Check again")).to_be_focused()
            expect(other_fix).to_be_disabled()
            assert log.locator("b").count() == 0
            assert "fake-browser-password" not in log.inner_text()
            assert_accessible(page)
        finally:
            (tmp_path / "finish").touch()

        expect(stale_panel).to_be_hidden()
        if exit_code == 0:
            expect(page.get_by_text("Bun installation completed", exact=True)).to_be_visible()
            expect(button).to_have_count(0)
            expect(page.get_by_role("button", name="Fix Allure")).to_be_enabled()
            expect(page.get_by_role("button", name="Check again")).to_be_focused()
        else:
            expect(page.get_by_text("Bun installation failed with exit code 7")).to_be_visible()
            expect(button).to_be_focused()
            expect(button).to_be_enabled()
        assert_accessible(page)
        assert [json.loads(line) for line in calls.read_text().splitlines()] == [list(fix.argv)]
        stale.close()
        other.close()
        page.close()


def test_shared_dashboard_launcher_refuses_and_records_installer_attempts(
    page: Page, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    (project / "environments").mkdir(parents=True)
    (project / "automation.yaml").write_text("name: Refuse installers\n", encoding="utf-8")
    (project / "environments/qa.yaml").write_text("apps: {}\n", encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\n"
        "from sta_fw import setup_fixes\n"
        "from sta_fw.dashboard import setup_page\n"
        "from sta_fw.setup_checks import CheckResult, InstallFix\n"
        "FIX = InstallFix('Bun', 'Fake installer probe', (sys.executable, '-c', 'pass'))\n"
        "def checks(*a, **kw):\n"
        "    return [CheckResult('Bun', 'warning', 'Missing', install=FIX)]\n"
        "setup_fixes.check_allure_tools = checks\n"
        "setup_page.run_checks = checks\n",
        encoding="utf-8",
    )

    log_path = tmp_path / "server.log"
    with _running_dashboard(
        project,
        tmp_path / "output",
        tmp_path / "work",
        log_path,
        extra_env={"PYTHONPATH": str(tmp_path), "BUN_INSTALL": str(tmp_path / "bun")},
    ) as port:
        page.goto(f"http://127.0.0.1:{port}/setup")
        page.get_by_role("button", name="Fix Bun").click()
        expect(page.get_by_text("Fake installer probe", exact=True)).to_be_visible()
        page.get_by_role("button", name="Install", exact=True).click()
        expect(page.get_by_text("Installer refused by the dashboard test launcher")).to_be_visible()
        assert "Refused installer attempt: Bun" in log_path.read_text(encoding="utf-8")
        page.close()


def test_setup_page_skip_link_and_keyboard_only_runs_checks(
    page: Page,
    dashboard_port: int,
) -> None:
    page.goto(f"http://127.0.0.1:{dashboard_port}/")
    status = page.get_by_role("status")
    expect(status).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)

    page.keyboard.press("Tab")
    skip_link = page.get_by_role("link", name="Skip to main content")
    expect(skip_link).to_be_focused()
    skip_box = skip_link.bounding_box()
    assert skip_box is not None
    assert skip_box["x"] >= 0
    assert skip_box["y"] >= 0

    page.keyboard.press("Enter")
    expect(page.locator("main#main-content")).to_be_focused()

    _watch_status(page)

    focused_label = ""
    for _ in range(30):
        page.keyboard.press("Tab")
        focused_label = str(
            page.evaluate(
                """() => {
                    const e = document.activeElement;
                    return e ? (e.getAttribute('aria-label') || e.textContent || '').trim() : '';
                }"""
            )
        )
        if focused_label.lower() == "check again":
            break

    assert focused_label.lower() == "check again"
    page.keyboard.press("Enter")
    _wait_for_recheck_cycle(page)
    expect(page.get_by_role("button", name="Check again")).to_be_focused()


def test_every_control_reached_by_keyboard_shows_a_focus_ring(
    page: Page,
    dashboard_port: int,
) -> None:
    page.goto(f"http://127.0.0.1:{dashboard_port}/")
    expect(page.get_by_role("status")).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)

    seen: list[tuple[str, str]] = []
    for _ in range(40):
        page.keyboard.press("Tab")
        label, style, tag = page.evaluate(
            """() => {
                const e = document.activeElement;
                const s = getComputedStyle(e);
                return [(e.getAttribute('aria-label') || e.textContent || '').trim(),
                        s.outlineStyle + ' ' + s.outlineWidth, e.tagName];
            }"""
        )
        if tag == "BODY" or (label, style) in seen:
            break
        seen.append((label, style))

    assert any(label == "Check again" for label, _ in seen)
    assert [label for label, style in seen if style != "solid 3px"] == []


BAD_HTTP_HEADERS: dict[str, dict[str, str]] = {
    "foreign-host": {"Host": "evil.example:80"},
    "rebinding-host": {"Host": "evil.example"},
    "foreign-origin": {"Origin": "http://evil.example"},
    "null-origin": {"Origin": "null"},
    "sec-fetch-site-cross-site": {"Sec-Fetch-Site": "cross-site"},
    "sec-fetch-site-same-site": {"Sec-Fetch-Site": "same-site"},
}


@pytest.mark.parametrize(
    "headers",
    list(BAD_HTTP_HEADERS.values()),
    ids=list(BAD_HTTP_HEADERS.keys()),
)
@pytest.mark.parametrize(
    "path",
    ["/", POLLING_PATH, f"{POLLING_PATH}&j=0"],
    ids=["page", "socketio-polling", "socketio-polling-jsonp"],
)
def test_http_guard_refuses_bad_headers(
    dashboard_port: int,
    path: str,
    headers: dict[str, str],
) -> None:
    response = httpx.get(f"http://127.0.0.1:{dashboard_port}{path}", headers=headers)

    assert response.status_code == 403
    assert response.headers.get("content-security-policy") == "frame-ancestors 'none'"
    assert response.headers.get("x-frame-options") == "DENY"


def test_http_guard_adds_frame_protection_headers(dashboard_port: int) -> None:
    response = httpx.get(f"http://127.0.0.1:{dashboard_port}/")

    assert response.status_code == 200
    assert response.headers.get("content-security-policy") == "frame-ancestors 'none'"
    assert response.headers.get("x-frame-options") == "DENY"


def test_http_guard_refuses_post_without_origin(dashboard_port: int) -> None:
    response = httpx.post(
        f"http://127.0.0.1:{dashboard_port}{POLLING_PATH}&sid=test",
        content="40",
    )

    assert response.status_code == 403
    assert response.headers.get("content-security-policy") == "frame-ancestors 'none'"
    assert response.headers.get("x-frame-options") == "DENY"


def test_socketio_polling_allowed_same_origin(dashboard_port: int) -> None:
    response = httpx.get(
        f"http://127.0.0.1:{dashboard_port}{POLLING_PATH}",
        headers={"Origin": f"http://127.0.0.1:{dashboard_port}"},
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "origin",
    ["http://evil.example", "null", None],
    ids=["foreign", "null", "missing"],
)
def test_websocket_guard_refuses_bad_origin(dashboard_port: int, origin: str | None) -> None:
    ws_origin = Origin(origin) if origin is not None else None
    with pytest.raises(InvalidStatus) as exc_info:
        connect(
            f"ws://127.0.0.1:{dashboard_port}{WS_PATH}",
            origin=ws_origin,
            open_timeout=5,
        ).close()

    assert exc_info.value.response.status_code == 403


def test_websocket_guard_refuses_foreign_host(dashboard_port: int) -> None:
    # Raw request: a client library adds its own Host header, and two Host headers are a 400 from
    # the server before the guard runs.
    request = (
        f"GET {WS_PATH} HTTP/1.1\r\n"
        f"Host: evil.example:{dashboard_port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Origin: http://127.0.0.1:{dashboard_port}\r\n"
        "\r\n"
    )
    with socket.create_connection(("127.0.0.1", dashboard_port), timeout=5) as sock:
        sock.sendall(request.encode("ascii"))
        status_line = sock.recv(1024).split(b"\r\n", 1)[0]

    assert status_line.split()[1] == b"403"


def test_websocket_allowed_same_origin(dashboard_port: int) -> None:
    with connect(
        f"ws://127.0.0.1:{dashboard_port}{WS_PATH}",
        origin=Origin(f"http://127.0.0.1:{dashboard_port}"),
        open_timeout=5,
    ) as ws:
        first = ws.recv(timeout=5)

    assert str(first).startswith("0")


def _is_non_loopback_ipv4(raw: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError:
        return False
    return not addr.is_loopback and not addr.is_unspecified


def _non_loopback_ipv4() -> str | None:
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if _is_non_loopback_ipv4(ip):
                return ip
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # UDP connect picks the outbound interface address without sending packets.
        sock.connect(("192.0.2.1", 80))
        ip = str(sock.getsockname()[0])
        if _is_non_loopback_ipv4(ip):
            return ip
    return None


def test_server_bound_to_loopback_only(dashboard_port: int) -> None:
    proc_tcp = Path("/proc/net/tcp")
    if proc_tcp.is_file():
        port_hex = f"{dashboard_port:04X}"
        loopback_int = int(struct.unpack("=I", socket.inet_aton("127.0.0.1"))[0])
        loopback_hex = f"{loopback_int:08X}"

        listening_v4: list[str] = []
        for line in proc_tcp.read_text(encoding="utf-8").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 4 and fields[3] == "0A":
                addr_hex, local_port = fields[1].split(":")
                if local_port == port_hex:
                    listening_v4.append(addr_hex)

        assert listening_v4 == [loopback_hex]

        proc_tcp6 = Path("/proc/net/tcp6")
        if proc_tcp6.is_file():
            listening_v6: list[str] = []
            for line in proc_tcp6.read_text(encoding="utf-8").splitlines()[1:]:
                fields = line.split()
                if len(fields) >= 4 and fields[3] == "0A":
                    addr_hex, local_port = fields[1].split(":")
                    if local_port == port_hex:
                        listening_v6.append(addr_hex)
            assert listening_v6 == []
        return

    non_loopback = _non_loopback_ipv4()
    if non_loopback is None:
        pytest.skip("machine has no non-loopback IPv4 address")
    try:
        with socket.create_connection((non_loopback, dashboard_port), timeout=1):
            pytest.fail(
                f"Dashboard accepted a connection on {non_loopback} instead of 127.0.0.1 only"
            )
    except OSError:
        return


def test_broken_config_shows_configuration_failure_and_is_accessible(
    page: Page,
    tmp_path: Path,
) -> None:
    project = tmp_path / "broken_project"
    output_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    project.mkdir()
    (project / "automation.yaml").write_text(
        "name: Broken Project\nunknown_option: true\n",
        encoding="utf-8",
    )

    with _running_dashboard(project, output_dir, work_dir, tmp_path / "broken.log") as port:
        page.goto(f"http://127.0.0.1:{port}/")
        status = page.get_by_role("status")
        expect(status).to_contain_text("1 failed", timeout=30_000)
        expect(page).to_have_title("Setup - Automation dashboard")
        expect(page.get_by_text("Project settings", exact=True)).to_be_visible()
        expect(page.get_by_text("Failed", exact=True)).to_be_visible()
        expect(page.get_by_text("automation.yaml", exact=False).first).to_be_visible()
        assert_accessible(page)


def test_script_tag_in_project_name_renders_as_literal_text(
    page: Page,
    tmp_path: Path,
) -> None:
    project = tmp_path / "xss_project"
    output_dir = tmp_path / "output"
    work_dir = tmp_path / "work"
    (project / "environments").mkdir(parents=True)
    (project / "automation.yaml").write_text(
        'name: "<script>alert(1)</script>"\nallure_report: false\n',
        encoding="utf-8",
    )
    (project / "environments" / "qa.yaml").write_text(
        "production: false\napps: {}\n",
        encoding="utf-8",
    )

    dialogs: list[str] = []

    def _on_dialog(dialog: Dialog) -> None:
        dialogs.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", _on_dialog)
    with _running_dashboard(project, output_dir, work_dir, tmp_path / "xss.log") as port:
        page.goto(f"http://127.0.0.1:{port}/")
        status = page.get_by_role("status")
        expect(status).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)
        heading = page.get_by_role("heading", level=1)
        expect(heading).to_have_text("<script>alert(1)</script>")
        expect(page).to_have_title("Setup - <script>alert(1)</script>")
        assert dialogs == []
        assert page.locator("[role='heading'] script").count() == 0
