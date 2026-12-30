"""Setup's "Passwords and keys": typing, saving, changing and keeping values off the page."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from dotenv import dotenv_values
from playwright.sync_api import Locator, Page, expect

from sta_fw.a11y import assert_accessible
from tests.integration.test_dashboard import _CHECKS_DONE_TIMEOUT_MS, _running_dashboard

pytestmark = pytest.mark.integration

_NAMES = ("FIRST_PASSWORD", "SECOND_PASSWORD", "THIRD_PASSWORD")
_COMPUTER_NAME = "COMPUTER_KEY"


@dataclass(frozen=True)
class _Setup:
    url: str
    project: Path

    def env_values(self) -> dict[str, str | None]:
        return dotenv_values(self.project / ".env")


@pytest.fixture
def setup_page(tmp_path: Path) -> Iterator[_Setup]:
    project = tmp_path / "project"
    (project / "apps" / "shop").mkdir(parents=True)
    (project / "environments").mkdir()
    (project / "automation.yaml").write_text("name: Passwords test\n", encoding="utf-8")
    secrets = ", ".join((*_NAMES, _COMPUTER_NAME))
    (project / "environments" / "qa.yaml").write_text(
        f"apps:\n  shop:\n    secrets: [{secrets}]\n", encoding="utf-8"
    )
    with _running_dashboard(
        project,
        tmp_path / "output",
        tmp_path / "work",
        tmp_path / "server.log",
        extra_env={_COMPUTER_NAME: "set-by-this-computer"},
    ) as port:
        yield _Setup(f"http://127.0.0.1:{port}/setup", project)


def _open(page: Page, setup: _Setup) -> None:
    page.goto(setup.url)
    expect(page.get_by_role("status")).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)
    expect(page.get_by_role("heading", name="Passwords and keys")).to_be_visible()


def _box(page: Page, name: str) -> Locator:
    return page.get_by_role("textbox", name=name)


def test_a_password_typed_key_by_key_is_saved_whole(page: Page, setup_page: _Setup) -> None:
    _open(page, setup_page)
    _box(page, "FIRST_PASSWORD").click()
    page.keyboard.type("abcdefgh", delay=60)
    page.get_by_role("button", name="Save FIRST_PASSWORD").click()

    expect(page.get_by_text("Saved FIRST_PASSWORD on this computer.")).to_be_visible(
        timeout=_CHECKS_DONE_TIMEOUT_MS
    )
    assert setup_page.env_values()["FIRST_PASSWORD"] == "abcdefgh"


def test_saving_one_password_keeps_what_is_typed_in_the_others(
    page: Page, setup_page: _Setup
) -> None:
    _open(page, setup_page)
    for name, text in zip(_NAMES, ("first-value", "second-typed", "third-typed"), strict=True):
        _box(page, name).click()
        page.keyboard.type(text, delay=20)
    page.get_by_role("button", name="Save FIRST_PASSWORD").click()

    expect(page.get_by_role("status")).to_have_text(
        "Saved FIRST_PASSWORD on this computer.", timeout=_CHECKS_DONE_TIMEOUT_MS
    )
    expect(_box(page, "SECOND_PASSWORD")).to_have_value("second-typed")
    expect(_box(page, "THIRD_PASSWORD")).to_have_value("third-typed")

    page.get_by_role("button", name="Check again").click()
    expect(page.get_by_role("status")).to_contain_text("checks:", timeout=_CHECKS_DONE_TIMEOUT_MS)
    expect(_box(page, "SECOND_PASSWORD")).to_have_value("second-typed")
    expect(_box(page, "THIRD_PASSWORD")).to_have_value("third-typed")
    assert setup_page.env_values() == {"FIRST_PASSWORD": "first-value"}


def test_change_then_cancel_keeps_the_saved_value(page: Page, setup_page: _Setup) -> None:
    (setup_page.project / ".env").write_text("FIRST_PASSWORD='kept-value'\n", encoding="utf-8")
    _open(page, setup_page)
    expect(page.get_by_role("button", name="Change FIRST_PASSWORD")).to_be_visible()
    assert_accessible(page)

    page.get_by_role("button", name="Change FIRST_PASSWORD").click()
    expect(_box(page, "FIRST_PASSWORD")).to_be_focused()
    assert_accessible(page)
    page.keyboard.type("not-saved", delay=20)
    page.get_by_role("button", name="Cancel changing FIRST_PASSWORD").click()

    expect(page.get_by_role("button", name="Change FIRST_PASSWORD")).to_be_focused()
    expect(page.get_by_role("status")).to_have_text("Kept the saved value of FIRST_PASSWORD.")
    assert setup_page.env_values()["FIRST_PASSWORD"] == "kept-value"


def test_saved_values_show_eight_dots_and_never_reach_the_page(
    page: Page, setup_page: _Setup
) -> None:
    (setup_page.project / ".env").write_text(
        "FIRST_PASSWORD='a-much-longer-saved-value'\n", encoding="utf-8"
    )
    _open(page, setup_page)
    _box(page, "SECOND_PASSWORD").click()
    page.keyboard.type("typed-key", delay=20)
    page.get_by_role("button", name="Save SECOND_PASSWORD").click()
    expect(page.get_by_role("status")).to_have_text(
        "Saved SECOND_PASSWORD on this computer.", timeout=_CHECKS_DONE_TIMEOUT_MS
    )
    page.reload()
    _open(page, setup_page)

    panel = page.get_by_role("region", name="Passwords and keys")
    expect(panel.get_by_text("•" * 8)).to_have_count(3)
    expect(panel.get_by_text("Saved", exact=True)).to_have_count(2)
    expect(panel.get_by_text("Set by this computer's settings")).to_be_visible()
    expect(panel.get_by_role("button", name=f"Change {_COMPUTER_NAME}")).to_have_count(0)
    expect(_box(page, "THIRD_PASSWORD")).to_be_visible()
    html = page.content()
    for value in ("a-much-longer-saved-value", "typed-key", "set-by-this-computer"):
        assert value not in html
