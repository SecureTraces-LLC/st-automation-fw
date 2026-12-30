"""The plain failure reasons, checked against messages captured from real failing Playwright checks.

Each file in `failure_messages/` is pytest's stored text of a small check that failed against a
local page; only the local folder paths in the tracebacks were made neutral.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sta_fw.failure_reasons import UNKNOWN_REASON, failure_reason
from sta_fw.handover import failed_by_a_person, needs_a_person, nobody_finished

_MESSAGES = Path(__file__).parent / "failure_messages"


def _captured(name: str) -> str:
    return (_MESSAGES / f"{name}.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("wrong_text", 'Expected "Total 12", but the page showed "Total 10".'),
        (
            "wrong_field_value",
            'Expected "new@example.test", but the page showed "old@example.test".',
        ),
        ("wrong_count", 'Expected "3", but the page showed "2".'),
        (
            "wrong_url",
            'Expected the page address "http://127.0.0.1:52503/checkout", but it was '
            '"http://127.0.0.1:52503/".',
        ),
        ("wrong_title", 'Expected the page title "Checkout", but it was "Shop".'),
        # A check with its own message puts that message where Playwright's wording would be.
        ("wrong_text_own_message", 'Expected "Total 12", but the page showed "Total 10".'),
        ("not_text_own_message", UNKNOWN_REASON),
        # A pattern or a list would put code in the sentence.
        ("wrong_text_pattern", UNKNOWN_REASON),
        ("wrong_text_list", UNKNOWN_REASON),
        ("wrong_url_pattern", UNKNOWN_REASON),
        ("missing_item", "Something the test looks for was not on the page."),
        ("disabled_button", "The test tried to use a button or field that was switched off."),
        ("page_never_loads", "The page did not finish loading within 2 seconds."),
        (
            "page_never_loads_with_screenshot_note",
            "The page did not finish loading within 2 seconds.",
        ),
        (
            "refused_connection",
            "The test could not reach the site. Check that the site is up and that you chose "
            "the right environment.",
        ),
        # A click that timed out does not say whether the item was missing, covered or slow.
        ("missing_item_click", UNKNOWN_REASON),
        # The site answered in both: it kept redirecting, or it sent nothing to show.
        ("redirect_loop", UNKNOWN_REASON),
        ("empty_answer", UNKNOWN_REASON),
    ],
)
def test_real_playwright_failures_get_the_reason_they_prove(name: str, reason: str) -> None:
    assert failure_reason(_captured(name), "case") == reason


def test_a_value_seen_while_waiting_is_not_reported_as_missing() -> None:
    message = _captured("wrong_text")
    assert "waiting for get_by_test_id" in message
    assert "not on the page" not in failure_reason(message, "case")


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            needs_a_person("A one-time code is needed"),
            "A sign-in step needed a person, such as for a code, a passkey or a captcha, and "
            "nobody could finish it. Run the test again with the browser shown and finish that "
            "step yourself.",
        ),
        (
            failed_by_a_person("A one-time code is needed"),
            "A person marked this test as failed while it waited for them.",
        ),
        (
            nobody_finished("30m", "A one-time code is needed"),
            "The test waited for a person to finish a step, but nobody finished it within "
            "30 minutes.",
        ),
    ],
)
def test_each_hand_over_ending_is_named(message: str, reason: str) -> None:
    # A person ending wins even while getting ready, where a sign-in usually happens.
    assert failure_reason(message, "setup") == reason


@pytest.mark.parametrize(
    ("message", "phase", "reason"),
    [
        (
            "E   KeyError: 'token'",
            "setup",
            "The test could not get ready, so its steps did not run. Check Setup, then try again.",
        ),
        (
            "CaseTimedOut: Case timed out after 15m",
            "case",
            "The test took longer than its limit of 15 minutes and was stopped.",
        ),
        (
            "CaseTimedOut: Case timed out after 1h in an earlier attempt",
            "case",
            "The test took longer than its limit of 1 hour and was stopped.",
        ),
        (
            "E   KeyError: 'token'",
            "teardown",
            "The test's steps passed, but cleaning up afterwards failed.",
        ),
        ("E   AssertionError: assert 3 == 4", "case", UNKNOWN_REASON),
        (None, None, UNKNOWN_REASON),
    ],
)
def test_framework_failures_get_their_reason(
    message: str | None, phase: str | None, reason: str
) -> None:
    assert failure_reason(message, phase) == reason


def test_a_check_that_expects_a_value_not_to_be_there_is_not_turned_round() -> None:
    message = (
        "E   AssertionError: Locator expected not to have text 'Total 10'\n"
        "E   Actual value: Total 10"
    )
    assert failure_reason(message, "case") == UNKNOWN_REASON


@pytest.mark.parametrize(
    "code",
    [
        "ERR_CONNECTION_REFUSED",
        "ERR_CONNECTION_RESET",
        "ERR_CONNECTION_TIMED_OUT",
        "ERR_NAME_NOT_RESOLVED",
        "ERR_INTERNET_DISCONNECTED",
        "ERR_ADDRESS_UNREACHABLE",
    ],
)
def test_only_errors_where_no_answer_came_say_the_site_was_not_reached(code: str) -> None:
    message = f"E   playwright._impl._errors.Error: Page.goto: net::{code} at https://shop.example/"
    assert failure_reason(message, "case").startswith("The test could not reach the site.")
