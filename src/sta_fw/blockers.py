"""Spotting what a sign-in page puts in front of a person: captchas, challenges, codes, passkeys.

Nothing here solves a blocker. It only names it, so the case can hand the browser to a person.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

# Wraps the browser's passkey calls so a page can tell that one asked for a passkey or security
# key; the call itself goes on unchanged. Added to every app's browser before its pages load.
WEBAUTHN_WATCH_SCRIPT = """
(() => {
  const credentials = globalThis.navigator && navigator.credentials;
  if (!credentials || credentials.__staFwWatched) return;
  for (const name of ["get", "create"]) {
    const original = credentials[name];
    if (typeof original !== "function") continue;
    credentials[name] = function (options) {
      // A conditional request only offers passkeys in autofill; a password still signs in.
      if (options && options.publicKey && options.mediation !== "conditional") {
        globalThis.__staFwPasskeyAsked = true;
      }
      return original.apply(this, arguments);
    };
  }
  credentials.__staFwWatched = true;
})();
"""

# Reads what the page shows a person, in one call: visible one-time code fields, whether a
# passkey was asked for, and the start of the visible text.
PAGE_FACTS_SCRIPT = """
() => {
  const shown = (el) => {
    if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) return false;
    const style = getComputedStyle(el);
    return style.visibility === "visible" && style.display !== "none";
  };
  const codeWords = new RegExp(
    "one.?time|otp|totp|mfa|2fa|two.?factor|verification.?code|passcode|security.?code|auth.?code",
    "i",
  );
  const codeField = [...document.querySelectorAll("input")].some((input) => {
    if (!shown(input) || input.type === "hidden") return false;
    if ((input.autocomplete || "").toLowerCase() === "one-time-code") return true;
    const names = [input.name, input.id, input.placeholder, input.getAttribute("aria-label")];
    return names.some((text) => text && codeWords.test(text));
  });
  const text = document.body ? (document.body.innerText || "").slice(0, 4000) : "";
  return { codeField, passkey: !!globalThis.__staFwPasskeyAsked, text };
}
"""

_CAPTCHA_HOSTS = (
    ("challenges.cloudflare.com", "A Cloudflare check"),
    ("hcaptcha.com", "A captcha (hCaptcha)"),
    ("recaptcha.net", "A captcha (reCAPTCHA)"),
    ("arkoselabs.com", "A captcha (Arkose)"),
    ("funcaptcha.com", "A captcha (Arkose)"),
)
_RECAPTCHA_PATH = re.compile(r"^/recaptcha/")
_CHALLENGE_TITLES = re.compile(r"^(just a moment|attention required)\b", re.IGNORECASE)
_CHALLENGE_TEXT = re.compile(
    r"verify (that )?you are (a )?human|checking (if the site connection is secure|your browser)"
    r"|i'?m not a robot|press and hold",
    re.IGNORECASE,
)
# Only wording that asks for a code now; help text about two-factor sign-in does not count.
_CODE_TEXT = re.compile(
    r"enter (the|your) (\d+.digit )?(verification |security |one.time |sign.in |login )?code"
    r"|we (just )?(sent|emailed|texted) (you )?(a|an|your) (\d+.digit )?"
    r"(verification |security |one.time |sign.in |login )?code",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PageFacts:
    """What the page shows, as `read_page_facts` reads it."""

    title: str = ""
    frame_urls: tuple[str, ...] = ()
    code_field: bool = False
    passkey_asked: bool = False
    text: str = ""


def _captcha_from_frames(frame_urls: Sequence[str]) -> str | None:
    for url in frame_urls:
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        host = (parts.hostname or "").lower()
        for known, name in _CAPTCHA_HOSTS:
            if host == known or host.endswith(f".{known}"):
                return name
        if host in {"www.google.com", "google.com"} and _RECAPTCHA_PATH.match(parts.path):
            return "A captcha (reCAPTCHA)"
    return None


def name_blocker(facts: PageFacts) -> str | None:
    """What stops an automated sign-in on this page, in words for a person, or None."""
    captcha = _captcha_from_frames(facts.frame_urls)
    if captcha is not None:
        return f"{captcha} asks you to prove you are a person"
    if _CHALLENGE_TITLES.match(facts.title.strip()) or _CHALLENGE_TEXT.search(facts.text):
        return "A browser check asks you to prove you are a person"
    # Only an actual request counts: many sign-in pages offer a passkey button beside the form.
    if facts.passkey_asked:
        return "A passkey or security key is needed"
    if facts.code_field or _CODE_TEXT.search(facts.text):
        return "A one-time code is needed (from an email, a text message or an authenticator app)"
    return None


class _FactsFrame(Protocol):
    @property
    def url(self) -> str: ...


class FactsPage(Protocol):
    """The part of a Playwright page `read_page_facts` uses."""

    @property
    def frames(self) -> Sequence[_FactsFrame]: ...

    def title(self) -> str: ...

    def evaluate(self, expression: str) -> object: ...


def read_page_facts(page: FactsPage) -> PageFacts:
    """Reads the page as a person would see it now; raises Playwright's error if it is gone."""
    raw = page.evaluate(PAGE_FACTS_SCRIPT)
    found = raw if isinstance(raw, dict) else {}
    text = found.get("text")
    return PageFacts(
        title=page.title(),
        frame_urls=tuple(frame.url for frame in page.frames),
        code_field=found.get("codeField") is True,
        passkey_asked=found.get("passkey") is True,
        text=text if isinstance(text, str) else "",
    )
