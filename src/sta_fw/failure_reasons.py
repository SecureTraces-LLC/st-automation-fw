"""Why a case failed, in one plain sentence; History and the run report both read it from here.

Each rule needs wording the error itself proves. A rule that would have to guess the cause is left
out, and anything no rule matches gets the honest fallback.
"""

from __future__ import annotations

import re

from sta_fw.handover import person_outcome

# Our own note when a screenshot fails after the real error; it never explains the failure.
SCREENSHOT_NOTE = "Capturing a step screenshot failed"
UNKNOWN_REASON = "This test failed, and we could not tell why."

# Only the browser errors that mean no answer came; a redirect loop or an aborted page did answer.
_CONNECTION_MARKS = (
    "net::ERR_CONNECTION_",
    "net::ERR_NAME_NOT_RESOLVED",
    "net::ERR_INTERNET_DISCONNECTED",
    "net::ERR_ADDRESS_UNREACHABLE",
    "ECONNREFUSED",
    "ConnectError",
    "ConnectionRefusedError",
    "Name or service not known",
    "getaddrinfo failed",
)
_CASE_LIMIT_RE = re.compile(r"Case timed out after (\d+(?:\.\d+)?)([smh])\b")
_PAGE_LOAD_RE = re.compile(r"Page\.goto: Timeout (\d+)ms exceeded")
# Playwright's own wording names what was checked. A check with its own message gives "Expected
# value" instead, and only the call log then says whether it was a "not_" check.
_EXPECTED_RE = re.compile(
    r"(?P<what>Locator|Page URL|Page title) expected to (?!not\b)[^'\n]*'(?P<value>[^\n]*)'\s*$",
    re.M,
)
_OWN_MESSAGE_EXPECTED_RE = re.compile(r"^(?:E\s+)?Expected value: '(?P<value>[^\n]*)'\s*$", re.M)
_NEGATED_CHECK = 'Expect "not_'
_ACTUAL_RE = re.compile(r"^(?:E\s+)?Actual value: (?P<value>[^\n]*?)\s*$", re.M)
_NOT_FOUND = "element(s) not found"
_NOT_ENABLED = "element is not enabled"
_UNITS = {"s": "second", "m": "minute", "h": "hour"}


def _amount(number: str, unit: str) -> str:
    return f"{number} {unit}" + ("" if number == "1" else "s")


def _without_own_notes(message: str) -> str:
    return "\n".join(line for line in message.splitlines() if SCREENSHOT_NOTE not in line)


def _person_sentence(message: str) -> str | None:
    outcome = person_outcome(message)
    if outcome is None:
        return None
    kind, waited = outcome
    if kind == "needed":
        return (
            "A sign-in step needed a person, such as for a code, a passkey or a captcha, and "
            "nobody could finish it. Run the test again with the browser shown and finish that "
            "step yourself."
        )
    if kind == "failed":
        return "A person marked this test as failed while it waited for them."
    words = _waited_words(waited)
    return f"The test waited for a person to finish a step, but nobody finished it within {words}."


def _waited_words(waited: str) -> str:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smh])", waited)
    return waited if match is None else _amount(match.group(1), _UNITS[match.group(2)])


def _is_code(value: str) -> bool:
    """A pattern or a list, which Playwright prints as Python code."""
    return value.startswith("re.compile(") or (value.startswith("[") and value.endswith("]"))


def _expected_and_actual(message: str) -> str | None:
    actual = _ACTUAL_RE.search(message)
    if actual is None or _NOT_FOUND in message:
        return None
    what = "Locator"
    if (expected := _EXPECTED_RE.search(message)) is not None:
        what = expected.group("what")
    elif _NEGATED_CHECK in message:
        return None
    else:
        expected = _OWN_MESSAGE_EXPECTED_RE.search(message)
        if expected is None:
            return None
    wanted, shown = expected.group("value"), actual.group("value")
    if _is_code(wanted) or _is_code(shown):
        return None
    if what == "Page URL":
        return f'Expected the page address "{wanted}", but it was "{shown}".'
    if what == "Page title":
        return f'Expected the page title "{wanted}", but it was "{shown}".'
    return f'Expected "{wanted}", but the page showed "{shown}".'


def failure_reason(message: str | None, phase: str | None) -> str:
    """One plain sentence a person who does not read code can act on; the first rule that fits."""
    text = _without_own_notes(message or "")
    if (person := _person_sentence(text)) is not None:
        return person
    if phase == "setup":
        return (
            "The test could not get ready, so its steps did not run. Check Setup, then try again."
        )
    if any(mark in text for mark in _CONNECTION_MARKS):
        return (
            "The test could not reach the site. Check that the site is up and that you chose "
            "the right environment."
        )
    if (limit := _CASE_LIMIT_RE.search(text)) is not None:
        amount = _amount(limit.group(1), _UNITS[limit.group(2)])
        return f"The test took longer than its limit of {amount} and was stopped."
    if (load := _PAGE_LOAD_RE.search(text)) is not None:
        seconds = f"{int(load.group(1)) / 1000:g}"
        return f"The page did not finish loading within {_amount(seconds, 'second')}."
    if (values := _expected_and_actual(text)) is not None:
        return values
    if _NOT_FOUND in text:
        return "Something the test looks for was not on the page."
    if _NOT_ENABLED in text:
        return "The test tried to use a button or field that was switched off."
    if phase == "teardown":
        return "The test's steps passed, but cleaning up afterwards failed."
    return UNKNOWN_REASON
