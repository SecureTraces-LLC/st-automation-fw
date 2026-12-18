"""Saved sign-ins: an app's browser storage state, kept per environment in the session folder.

A saved sign-in holds the cookies and tokens of a signed-in session, so it is a secret: it lives
only in the session folder (the local work folder unless the project chose its own folder), never
in the output folder, a report or a backup.
"""

from __future__ import annotations

import contextlib
import hashlib
from dataclasses import dataclass
from pathlib import Path

import pytest

from sta_fw.files import (
    FileReadError,
    check_unlinked_path,
    read_unlinked_bounded,
    unlinked_file,
    write_bytes_atomic,
    write_inside,
)

SIGN_INS_DIRNAME = "sign-ins"
# Larger than any storage state an app needs; a bigger file is ignored, not loaded.
MAX_SAVED_SIGN_IN_BYTES = 20_000_000

SAVED_SIGN_INS_KEY: pytest.StashKey[SavedSignIns] = pytest.StashKey()


@dataclass(frozen=True)
class SavedSignIns:
    """Where the saved sign-ins of one environment's apps live in the session folder `work`."""

    work: Path
    environment: str

    def _relative(self, app: str, address: str | None) -> Path:
        # A changed address starts afresh rather than offering another site's cookies.
        digest = hashlib.sha256((address or "").encode("utf-8")).hexdigest()[:12]
        return Path(SIGN_INS_DIRNAME, self.environment, f"{app}-{digest}.json")

    def read(self, app: str, address: str | None) -> bytes | None:
        """The app's saved sign-in, or None when there is none that can be read safely."""
        try:
            return read_unlinked_bounded(
                self.work, self._relative(app, address), max_bytes=MAX_SAVED_SIGN_IN_BYTES
            )
        except OSError, FileReadError:
            return None

    def save(self, app: str, address: str | None, state: bytes) -> bool:
        """Saves the app's sign-in, readable by this user only; False when it could not be."""
        target = self.work / self._relative(app, address)
        try:
            # No link anywhere below the session folder, so one environment's sign-in cannot
            # land on another's.
            check_unlinked_path(self.work, target)
            write_inside(target, self.work, lambda path: write_bytes_atomic(path, state))
        except OSError:
            return False
        return True

    def forget(self, app: str, address: str | None, *, only: bytes | None = None) -> None:
        """Deletes the app's saved sign-in; with `only`, only while it still holds those bytes,
        so a sign-in another worker saved meanwhile stays."""
        relative = self._relative(app, address)
        with contextlib.suppress(OSError):
            if only is not None and self.read(app, address) != only:
                return
            unlinked_file(self.work, relative).unlink()


def configure_saved_sign_ins(config: pytest.Config, work: Path, environment: str) -> None:
    config.stash[SAVED_SIGN_INS_KEY] = SavedSignIns(work, environment)
