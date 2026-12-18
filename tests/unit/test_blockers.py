from __future__ import annotations

from dataclasses import dataclass

import pytest

from sta_fw.blockers import PAGE_FACTS_SCRIPT, PageFacts, name_blocker, read_page_facts

_PROVE = "asks you to prove you are a person"


@pytest.mark.parametrize(
    ("frame_url", "named"),
    [
        ("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b", "A Cloudflare check"),
        (
            "https://newassets.hcaptcha.com/captcha/v1/abc/static/hcaptcha.html",
            "A captcha (hCaptcha)",
        ),
        ("https://hcaptcha.com/1/api.js", "A captcha (hCaptcha)"),
        ("https://www.recaptcha.net/recaptcha/api2/anchor", "A captcha (reCAPTCHA)"),
        ("https://www.google.com/recaptcha/api2/bframe", "A captcha (reCAPTCHA)"),
        ("https://google.com/recaptcha/enterprise/anchor", "A captcha (reCAPTCHA)"),
        ("https://client-api.arkoselabs.com/fc/gc/", "A captcha (Arkose)"),
        ("https://api.funcaptcha.com/fc/api/", "A captcha (Arkose)"),
        ("https://CHALLENGES.Cloudflare.com/x", "A Cloudflare check"),
    ],
    ids=[
        "cloudflare",
        "hcaptcha-subdomain",
        "hcaptcha",
        "recaptcha-net",
        "recaptcha-on-google",
        "recaptcha-on-bare-google",
        "arkose",
        "funcaptcha",
        "host-case",
    ],
)
def test_a_captcha_frame_is_named_for_a_person(frame_url: str, named: str) -> None:
    facts = PageFacts(title="Sign in", frame_urls=("https://app.example.com/", frame_url))

    assert name_blocker(facts) == f"{named} {_PROVE}"


@pytest.mark.parametrize(
    "frame_url",
    [
        "https://challenges.cloudflare.com.evil.test/x",
        "https://evilchallenges.cloudflare.com/x",
        "https://evil.test/challenges.cloudflare.com/",
        "https://notcaptcha.com/hcaptcha.com",
        "https://hcaptcha.com.evil.test/",
        "https://www.google.com/maps/embed",
        "https://google.com.evil.test/recaptcha/api2/anchor",
        "not a url at all",
        "http://[bad",
        "",
    ],
)
def test_look_alike_frame_hosts_are_not_a_captcha(frame_url: str) -> None:
    assert name_blocker(PageFacts(title="Sign in", frame_urls=(frame_url,))) is None


@pytest.mark.parametrize(
    "title",
    ["Just a moment...", "  just a moment", "Attention Required! | Cloudflare"],
)
def test_a_browser_check_title_is_named(title: str) -> None:
    assert name_blocker(PageFacts(title=title)) == f"A browser check {_PROVE}"


@pytest.mark.parametrize(
    "text",
    [
        "Verify you are human by completing the action below.",
        "Checking if the site connection is secure",
        "Checking your browser before accessing the site",
        "I'm not a robot",
        "Press and hold the button",
    ],
)
def test_browser_check_text_is_named(text: str) -> None:
    assert name_blocker(PageFacts(title="Example", text=text)) == f"A browser check {_PROVE}"


def test_a_title_that_only_contains_the_words_is_not_a_check() -> None:
    assert name_blocker(PageFacts(title="Orders - please wait list")) is None
    assert name_blocker(PageFacts(title="Waiting list")) is None
    assert name_blocker(PageFacts(title="Please wait")) is None


@pytest.mark.parametrize(
    "text",
    [
        "Open your authenticator app",
        "Two-factor authentication keeps your account safe",
        "Set up two-step verification in your settings",
    ],
)
def test_help_text_about_codes_is_not_a_blocker(text: str) -> None:
    assert name_blocker(PageFacts(title="Account", text=text)) is None


def test_a_passkey_is_named_only_when_the_page_asked_for_one() -> None:
    assert (
        name_blocker(PageFacts(title="Sign in", passkey_asked=True))
        == "A passkey or security key is needed"
    )


def test_a_sign_in_page_that_only_offers_a_passkey_button_is_not_blocked() -> None:
    facts = PageFacts(
        title="Sign in",
        text="Email\nPassword\nSign in\nSign in with a passkey\nUse a security key",
        passkey_asked=False,
    )

    assert name_blocker(facts) is None


def test_a_visible_one_time_code_field_is_named() -> None:
    message = name_blocker(PageFacts(title="Verify", code_field=True))

    assert message is not None
    assert message.startswith("A one-time code is needed")


@pytest.mark.parametrize(
    "text",
    [
        "Enter the code we sent you",
        "Enter your 6-digit code",
        "Enter your verification code",
        "We just sent you a 6-digit code by email",
        "We emailed you a security code",
    ],
)
def test_code_text_is_named(text: str) -> None:
    message = name_blocker(PageFacts(title="Verify", text=text))

    assert message is not None
    assert message.startswith("A one-time code is needed")


def test_a_normal_page_has_no_blocker() -> None:
    facts = PageFacts(
        title="Orders",
        frame_urls=("https://app.example.com/", "https://www.youtube.com/embed/x"),
        text="Orders\nNew order\nSearch",
    )

    assert name_blocker(facts) is None
    assert name_blocker(PageFacts()) is None


def test_a_captcha_is_named_before_a_code_or_passkey() -> None:
    facts = PageFacts(frame_urls=("https://hcaptcha.com/x",), code_field=True, passkey_asked=True)

    assert name_blocker(facts) == f"A captcha (hCaptcha) {_PROVE}"


def test_a_passkey_is_named_before_a_code() -> None:
    facts = PageFacts(code_field=True, passkey_asked=True)

    assert name_blocker(facts) == "A passkey or security key is needed"


@dataclass
class _Frame:
    url: str


class _Page:
    def __init__(self, found: object, *, title: str = "Sign in", frames: list[str] | None = None):
        self.found = found
        self._title = title
        self.frames = [_Frame(url) for url in frames or []]
        self.expressions: list[str] = []

    def title(self) -> str:
        return self._title

    def evaluate(self, expression: str) -> object:
        self.expressions.append(expression)
        return self.found


def test_page_facts_are_read_from_the_page_in_one_evaluation() -> None:
    page = _Page(
        {"codeField": True, "passkey": True, "text": "Enter the code"},
        title="Verify",
        frames=["https://app.example.com/", "https://hcaptcha.com/x"],
    )

    facts = read_page_facts(page)

    assert facts == PageFacts(
        title="Verify",
        frame_urls=("https://app.example.com/", "https://hcaptcha.com/x"),
        code_field=True,
        passkey_asked=True,
        text="Enter the code",
    )
    assert page.expressions == [PAGE_FACTS_SCRIPT]


@pytest.mark.parametrize(
    "found",
    [None, "text", [], {}, {"codeField": 1, "passkey": "yes", "text": 5}],
    ids=["none", "string", "list", "empty", "wrong-types"],
)
def test_page_facts_ignore_what_the_page_script_returned_in_the_wrong_shape(found: object) -> None:
    facts = read_page_facts(_Page(found, title="T"))

    assert facts == PageFacts(title="T")
