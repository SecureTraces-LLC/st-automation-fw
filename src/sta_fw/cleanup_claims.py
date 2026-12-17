"""Names of restartable cleanup claims in run storage."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from sta_fw.runs import is_run_id

# Everything in a run folder sits deeper by the claim name while it is claimed. Windows refuses
# paths over 260 characters unless long paths are enabled, so the owner and the directory's
# identity are short digests and the name has no random part: one owner claims a directory once.
OWNER_DIGITS = 12
_IDENTITY_DIGITS = 16
_CLAIM_NAME = re.compile(
    rf"\.cleanup-(?P<owner>[0-9a-f]{{{OWNER_DIGITS}}})-(?P<identity>[0-9a-f]{{{_IDENTITY_DIGITS}}})"
    r"-(?P<run>.+)"
)


def identity_tag(identity: tuple[int, int]) -> str:
    device, inode = identity
    return hashlib.sha256(f"{device}:{inode}".encode()).hexdigest()[:_IDENTITY_DIGITS]


@dataclass(frozen=True)
class CleanupClaim:
    folder: Path
    owner: str
    identity: str
    run_id: str

    @classmethod
    def create(cls, root: Path, owner: str, identity: tuple[int, int], run_id: str) -> CleanupClaim:
        tag = identity_tag(identity)
        folder = root / f".cleanup-{owner}-{tag}-{run_id}"
        os.mkdir(folder, 0o700)
        return cls(folder, owner, tag, run_id)

    @classmethod
    def parse(cls, folder: Path) -> CleanupClaim | None:
        match = _CLAIM_NAME.fullmatch(folder.name)
        if match is None or not is_run_id(match["run"]):
            return None
        return cls(folder, match["owner"], match["identity"], match["run"])

    def holds(self, identity: tuple[int, int]) -> bool:
        return identity_tag(identity) == self.identity
