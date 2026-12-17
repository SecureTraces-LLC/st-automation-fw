"""How every dashboard page shows times and masks the text it shows."""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

from sta_fw.config import ConfigError, Project
from sta_fw.masking import Masker, project_masker


def format_case_counts(counts: Iterable[tuple[str, int]]) -> str:
    return ", ".join(
        f"{count} {status}" + ("s" if status == "error" and count != 1 else "")
        for status, count in counts
    )


def format_local_time(moment: datetime, *, tz: tzinfo | None = None) -> str:
    """`moment` in the machine's time zone (or `tz`), as `YYYY-MM-DD HH:MM:SS ZONE (UTC+hh:mm)`."""
    local = moment.astimezone(tz)
    offset = local.utcoffset() or timedelta(0)
    sign = "-" if offset < timedelta(0) else "+"
    minutes = abs(int(offset.total_seconds())) // 60
    offset_text = f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"
    stamp = local.strftime("%Y-%m-%d %H:%M:%S")
    name = local.tzname()
    if not name or name == offset_text:
        return f"{stamp} {offset_text}"
    return f"{stamp} {name} ({offset_text})"


def datetime_value(moment: datetime) -> str:
    """The machine-readable value of a `<time datetime>` attribute: the instant in UTC."""
    return moment.astimezone(UTC).isoformat()


def display_masker(project: Project, environ: Mapping[str, str]) -> Masker:
    """Masks every declared secret and the project folder in text shown on a page."""
    try:
        return project_masker(project, environ)
    except ConfigError:
        # An unreadable .env still leaves the project folder to hide.
        return Masker([], project.root)


def hide_paths(masker: Masker, text: str) -> str:
    """`masker`'s masking, then the home folder hidden too, so no shown text names the user."""
    text = masker.mask_whole(text)
    with contextlib.suppress(RuntimeError, OSError):
        text = Masker([], Path.home()).mask_whole(text)
    return text
