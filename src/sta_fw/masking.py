"""Masking of text the framework stores or publishes: known secret values, project paths, length."""

from __future__ import annotations

import base64
import contextlib
import copy
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import EllipsisType
from typing import Literal
from urllib.parse import quote, quote_plus

import pytest

from sta_fw.config import Project
from sta_fw.secrets import secret_values

MASK = "****"
MAX_STORED_CHARS = 2000
MIN_SECRET_CHARS = 4
# pytest shortens a long repr around this, so a secret straddling the cut no longer matches.
_ELLIPSIS = "..."
# Shorter fragments beside an ellipsis would too often be ordinary text.
_MIN_FRAGMENT_CHARS = 3
_URL_SAFE_BASE64 = str.maketrans("+/", "-_")


class Masker:
    """Masks a run's known secret values, its project folder and the user's home folder in text
    before it is stored or shown."""

    def __init__(
        self,
        secret_values: Iterable[str],
        project_root: Path | None = None,
        platform: str = sys.platform,
        *,
        min_secret_chars: int = MIN_SECRET_CHARS,
        home: Path | EllipsisType | None = ...,
    ) -> None:
        """`home` is the folder shown as `~`; by default the user's own."""
        self._min_secret_chars = min_secret_chars
        self._secrets: list[str] = []
        self._printed: list[str] = []
        self._add_secrets(secret_values)
        self._root_pattern = _root_pattern(project_root, platform)
        self._home_pattern = _root_pattern(_user_home() if home is ... else home, platform)

    def _add_secrets(self, secret_values: Iterable[str]) -> None:
        values = [value for value in secret_values if len(value) >= self._min_secret_chars]
        printed = {form for value in values for form in _printed_forms(value)}
        encoded = {
            form
            for value in values
            for form in _base64_forms(value)
            if len(form) >= self._min_secret_chars
        }
        # Longest first, so a secret that contains another is never left partly visible.
        self._secrets = sorted({*self._secrets, *printed, *encoded}, key=len, reverse=True)
        self._printed = sorted({*self._printed, *printed}, key=len, reverse=True)

    def with_secrets(self, secret_values: Iterable[str]) -> Masker:
        """This masker, also masking `secret_values`."""
        combined = copy.copy(self)
        combined._add_secrets(secret_values)
        return combined

    def contains_secret(self, text: str) -> bool:
        return any(value in text for value in self._secrets)

    def mask(self, text: str, *, keep: Literal["first", "last"] = "first") -> str:
        text = self.mask_whole(text)
        if len(text) <= MAX_STORED_CHARS:
            return text
        # Masked before cutting, so no fragment of a secret straddling the cut survives.
        return text[-MAX_STORED_CHARS:] if keep == "last" else text[:MAX_STORED_CHARS]

    def mask_whole(self, text: str) -> str:
        """Masks without cutting to the stored length, for text that is shown but not stored."""
        # Paths first: a secret inside the project path would otherwise break the prefix.
        if self._root_pattern is not None:
            text = self._root_pattern.sub(_relative_to_root, text)
        # After the project, which stays relative even inside the home folder; a home path names
        # the user.
        if self._home_pattern is not None:
            text = self._home_pattern.sub(_relative_to_home, text)
        for value in self._secrets:
            text = text.replace(value, MASK)
        return self._mask_beside_ellipses(text)

    def _mask_beside_ellipses(self, text: str) -> str:
        if _ELLIPSIS not in text or not self._printed:
            return text
        pieces = text.split(_ELLIPSIS)
        for index in range(len(pieces) - 1):
            before, after = pieces[index], pieces[index + 1]
            if tail := _fragment_length(
                before, self._printed, end=True, minimum=_MIN_FRAGMENT_CHARS
            ):
                pieces[index] = before[:-tail] + MASK
            if head := _fragment_length(
                after, self._printed, end=False, minimum=_MIN_FRAGMENT_CHARS
            ):
                pieces[index + 1] = MASK + after[head:]
        return _ELLIPSIS.join(pieces)

    def mask_error(self, text: str) -> str:
        # A traceback names the failing line at its end.
        return self.mask(text, keep="last")

    def cut_secret_fragments(self, text: str, *, start: bool = False, end: bool = False) -> str:
        """Removes what may be the rest of a secret cut off at the start, or the beginning of one
        still being written at the end, of a window onto a longer text; such a fragment no longer
        matches the known value, so masking would leave it visible."""
        head = _fragment_length(text, self._secrets, end=False) if start else 0
        tail = _fragment_length(text, self._secrets, end=True) if end else 0
        return text[head : len(text) - tail] if head + tail < len(text) else ""


def _fragment_length(text: str, forms: Sequence[str], *, end: bool, minimum: int = 1) -> int:
    """The length of the longest part of a secret that `text` ends with (the secret's start), or
    begins with (the secret's end), shorter than the whole and at least `minimum` long."""
    found = 0
    for form in forms:
        for n in range(len(form) - 1, max(found, minimum - 1), -1):
            if text.endswith(form[:n]) if end else text.startswith(form[-n:]):
                found = n
                break
    return found


def _printed_forms(value: str) -> set[str]:
    # Error text often shows a value through repr(), which escapes backslashes, control characters
    # and, only when the text holds both quote kinds, the single quote: all those forms are masked.
    both_quotes = repr(value + "'\"")[1:-4]
    return {
        value,
        value.encode("unicode_escape").decode("ascii"),
        repr(value)[1:-1],
        both_quotes,
        # A URL or form body in an HTTP client's or a browser's error.
        quote(data := _utf8(value), safe=""),
        quote(data),
        quote_plus(data),
        # A JSON body or log line, with and without \u escapes for non-ASCII characters.
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
    }


def _utf8(value: str) -> bytes:
    # A variable's undecodable bytes come back as they were; nothing else may stop the masker.
    try:
        return value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace")


def _base64_forms(value: str) -> set[str]:
    """The base64 characters, standard and URL-safe, that only the value's bytes decide, at each
    of the three offsets it can have inside a longer encoded text such as `user:value` in a Basic
    auth header; the characters that also carry a neighbour's bits stay, as no fixed text has
    them."""
    data = _utf8(value)
    forms: set[str] = set()
    for offset in range(3):
        encoded = base64.b64encode(bytes(offset) + data).decode("ascii")
        # Character i holds bits 6i to 6i+6; the value holds bits 8*offset to 8*(offset+len).
        core = encoded[-(-8 * offset // 6) : 8 * (offset + len(data)) // 6]
        forms.update((core, core.translate(_URL_SAFE_BASE64)))
    return forms


# A separator as printed: "/", "\\", or "\\\\" when a path is shown through repr().
_SEPARATOR = r"(?:/|\\{1,2})"
# What may follow the root itself, as in pytest's "rootdir: /abs/project" line; a letter, digit,
# "-" or "." would make it a sibling folder such as /abs/project-old.
_ROOT_END = r"(?=[\s'\":,)]|\Z)"


def _relative_to_root(match: re.Match[str]) -> str:
    return "" if match.group("sep") else "."


def _relative_to_home(match: re.Match[str]) -> str:
    return "~" + (match.group("sep") or "")


def _user_home() -> Path | None:
    try:
        return Path.home()
    except RuntimeError, KeyError, OSError:
        return None


def _root_pattern(project_root: Path | None, platform: str) -> re.Pattern[str] | None:
    if project_root is None:
        return None
    forms = {str(project_root), project_root.as_posix()}
    with contextlib.suppress(OSError, RuntimeError):
        forms.add(str(project_root.resolve()))
    alternatives: set[str] = set()
    for form in forms:
        parts = [part for part in re.split(r"[/\\]+", form) if part]
        if not parts:
            continue
        leading = _SEPARATOR if form[:1] in "/\\" else ""
        alternatives.add(leading + _SEPARATOR.join(re.escape(part) for part in parts))
    if not alternatives:
        return None
    # Windows paths ignore case, and Python may print a path in a different case than configured.
    flags = re.IGNORECASE if platform == "win32" else 0
    roots = "|".join(sorted(alternatives, key=len, reverse=True))
    return re.compile(f"(?:{roots})(?:(?P<sep>{_SEPARATOR})|{_ROOT_END})", flags)


def run_secrets(
    project: Project, env_name: str, environ: Mapping[str, str] = os.environ
) -> tuple[dict[str, str], Masker]:
    """The values of the names `env_name` declares, and the masker every text of its run uses."""
    declared = project.environments[env_name].declared_secrets
    values = secret_values(declared, project.root, environ=environ)
    return values, Masker(values.values(), project.root)


def short_secrets_problem(env_name: str, values: Mapping[str, str]) -> str | None:
    """Why a run on `env_name` is refused when a secret value is too short to be masked."""
    short = [name for name, value in values.items() if len(value) < MIN_SECRET_CHARS]
    if not short:
        return None
    return (
        f"Secrets of {env_name} shorter than {MIN_SECRET_CHARS} characters: {', '.join(short)}; "
        "masking so short a value would change ordinary text, so it cannot be kept out of "
        f"stored and published text. Use a value of at least {MIN_SECRET_CHARS} characters."
    )


def secret_variant_problem(case_ids: Iterable[str]) -> str:
    """Why cases whose parametrized variant id holds a secret value are refused."""
    return (
        "A parametrized variant id contains a secret value; give those parameters an ids= "
        f"that holds no secret: {', '.join(dict.fromkeys(case_ids))}"
    )


def project_masker(project: Project, environ: Mapping[str, str] = os.environ) -> Masker:
    """A masker for text that may hold any environment's secrets: every declared name is masked."""
    names = {name for env in project.environments.values() for name in env.declared_secrets}
    return Masker(secret_values(names, project.root, environ=environ).values(), project.root)


MASKER_KEY: pytest.StashKey[Masker] = pytest.StashKey()
