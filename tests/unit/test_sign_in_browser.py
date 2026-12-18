from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from sta_fw import sign_in_browser
from sta_fw.browser_modes import (
    PROFILE_SNAPSHOT_FILENAME,
    profile_folder,
    profile_in_use_message,
    profile_lock,
)
from sta_fw.sign_in_browser import (
    EXIT_CLOSED,
    EXIT_FAILED,
    EXIT_IN_USE,
    SNAPSHOT_EVERY_MS,
    _parse,
    main,
    run,
)


class _FakePage:
    def __init__(self, events: list[str] | None = None) -> None:
        self.visited: list[str] = []
        self._events = events

    def goto(self, url: str, *, wait_until: str) -> None:
        assert wait_until == "commit"
        self.visited.append(url)
        if self._events is not None:
            self._events.append(f"goto {url}")


class _FakeContext:
    def __init__(self, root: Path, *, open_for: int = 0) -> None:
        self._root = root
        self._open_for = open_for
        self.events: list[str] = []
        self.pages = [_FakePage(self.events)]
        self.restored: list[list[dict[str, object]]] = []
        self.closed = False
        self.lock_held_while_open: bool | None = None
        self.snapshots = 0

    def add_cookies(self, cookies: list[dict[str, object]]) -> None:
        self.events.append("add_cookies")
        self.restored.append(cookies)

    def new_page(self) -> _FakePage:
        self.events.append("new_page")
        page = _FakePage(self.events)
        self.pages.append(page)
        return page

    def cookies(self) -> list[dict[str, object]]:
        self.snapshots += 1
        return [{"name": "session", "value": str(self.snapshots)}]

    def wait_for_event(self, event: str, *, timeout: float) -> None:
        assert (event, timeout) == ("close", SNAPSHOT_EVERY_MS)
        with profile_lock(self._root) as free:
            self.lock_held_while_open = not free
        if self._open_for > 0:
            # The window is still open when the wait ends.
            self._open_for -= 1
            raise PlaywrightTimeoutError("Timeout 2000ms exceeded")

    def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, context: _FakeContext) -> None:
        self._context = context
        self.launches: list[tuple[str, str | None, bool, bool]] = []

    def launch_persistent_context(
        self, user_data_dir: str, *, channel: str | None, headless: bool, no_viewport: bool
    ) -> _FakeContext:
        self.launches.append((user_data_dir, channel, headless, no_viewport))
        return self._context


class _FakePlaywright:
    def __init__(self, context: _FakeContext) -> None:
        self.chromium = _FakeChromium(context)

    def __enter__(self) -> _FakePlaywright:
        return self

    def __exit__(self, *exc_info: object) -> None:
        del exc_info


def test_arguments_take_the_root_a_channel_and_repeated_urls() -> None:
    args = _parse(
        ["--root", "sessions", "--channel", "msedge", "--url", "https://a.test/", "--url", "b"]
    )

    assert args.root == Path("sessions")
    assert args.channel == "msedge"
    assert args.url == ["https://a.test/", "b"]


def test_arguments_default_to_no_channel_and_no_urls() -> None:
    args = _parse(["--root", "sessions"])

    assert args.channel is None
    assert args.url == []


def test_arguments_require_the_root(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _parse(["--url", "https://a.test/"])

    assert exc_info.value.code == 2
    assert "--root" in capsys.readouterr().err


def test_run_stops_with_in_use_while_the_profile_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_playwright() -> object:
        pytest.fail("the browser must not start while the profile is in use")

    monkeypatch.setattr(sign_in_browser, "sync_playwright", _no_playwright)

    with profile_lock(tmp_path) as held:
        assert held is True
        assert run(tmp_path, ["https://a.test/"], None) == EXIT_IN_USE
        assert main(["--root", str(tmp_path)]) == EXIT_IN_USE

    assert profile_in_use_message() in capsys.readouterr().err
    assert not profile_folder(tmp_path).exists()


def test_run_opens_a_tab_per_url_and_holds_the_lock_until_the_window_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _FakeContext(tmp_path)
    pw = _FakePlaywright(context)
    monkeypatch.setattr(sign_in_browser, "sync_playwright", lambda: pw)

    code = run(tmp_path, ["https://a.test/", "https://b.test/"], "msedge")

    assert code == EXIT_CLOSED
    assert pw.chromium.launches == [(str(profile_folder(tmp_path)), "msedge", False, True)]
    assert profile_folder(tmp_path).is_dir()
    assert [page.visited for page in context.pages] == [["https://a.test/"], ["https://b.test/"]]
    assert context.lock_held_while_open is True
    assert context.snapshots == 1
    assert (profile_folder(tmp_path) / PROFILE_SNAPSHOT_FILENAME).is_file()
    assert context.closed is True
    with profile_lock(tmp_path) as free:
        assert free is True


def test_run_keeps_copying_the_cookies_after_a_copy_could_not_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _FakeContext(tmp_path, open_for=2)
    monkeypatch.setattr(sign_in_browser, "sync_playwright", lambda: _FakePlaywright(context))
    snapshot = profile_folder(tmp_path) / PROFILE_SNAPSHOT_FILENAME
    # A folder where the copy goes: every write fails.
    snapshot.mkdir(parents=True)

    assert run(tmp_path, ["https://a.test/"], None) == EXIT_CLOSED

    assert context.snapshots == 3
    assert snapshot.is_dir()
    assert context.closed is True


def test_run_puts_the_snapshot_cookies_back_before_it_opens_the_apps_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = {"name": "kept", "value": "v", "domain": "a.test", "path": "/", "expires": -1}
    snapshot = profile_folder(tmp_path) / PROFILE_SNAPSHOT_FILENAME
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps({"cookies": [kept]}), encoding="utf-8")
    context = _FakeContext(tmp_path)
    monkeypatch.setattr(sign_in_browser, "sync_playwright", lambda: _FakePlaywright(context))

    assert run(tmp_path, ["https://a.test/", "https://b.test/"], None) == EXIT_CLOSED

    assert context.restored == [[kept]]
    assert context.events == [
        "add_cookies",
        "goto https://a.test/",
        "new_page",
        "goto https://b.test/",
    ]


def test_run_fails_without_starting_the_browser_when_the_profile_folder_is_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = tmp_path / "real-profile"
    real.mkdir()
    root = tmp_path / "sessions"
    root.mkdir()
    try:
        profile_folder(root).symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")

    def _no_playwright() -> object:
        pytest.fail("the browser must not start on a linked profile folder")

    monkeypatch.setattr(sign_in_browser, "sync_playwright", _no_playwright)

    assert run(root, ["https://a.test/"], None) == EXIT_FAILED

    err = capsys.readouterr().err
    assert "The sign-in profile folder cannot be used (PathOutsideBaseError)" in err
    assert str(real) not in err
    with profile_lock(root) as free:
        assert free is True
