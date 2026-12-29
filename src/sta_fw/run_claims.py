"""Work folders this process has claimed for its runs, held from a run's start until it ends."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from sta_fw.run_request import RunStartError
from sta_fw.runlock import run_in_progress_message

# Track runs owned by this process until finalisation.
_CLAIMS_LOCK = threading.Lock()
_CLAIMS: dict[str, str] = {}


def _work_key(work: Path) -> str:
    try:
        resolved = work.resolve()
    except OSError, RuntimeError:
        resolved = work
    key = str(resolved)
    return key.casefold() if sys.platform == "win32" else key


def _claim(work: Path, run_id: str) -> str:
    key = _work_key(work)
    with _CLAIMS_LOCK:
        holder = _CLAIMS.get(key)
        if holder is not None:
            raise RunStartError(run_in_progress_message(holder), holder=holder)
        _CLAIMS[key] = run_id
    return key


def _release_claim(key: str, run_id: str) -> None:
    with _CLAIMS_LOCK:
        if _CLAIMS.get(key) == run_id:
            del _CLAIMS[key]


def _is_claimed(work: Path) -> bool:
    with _CLAIMS_LOCK:
        return _work_key(work) in _CLAIMS
