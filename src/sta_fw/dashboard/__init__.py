"""Local NiceGUI dashboard package."""

from __future__ import annotations

from sta_fw.dashboard.app import build_dashboard, open_in_file_manager, run_dashboard
from sta_fw.dashboard.guard import RequestGuard, validate_port
from sta_fw.setup_checks import CheckResult, CheckStatus, run_checks, summarize_checks

__all__ = [
    "CheckResult",
    "CheckStatus",
    "RequestGuard",
    "build_dashboard",
    "open_in_file_manager",
    "run_checks",
    "run_dashboard",
    "summarize_checks",
    "validate_port",
]
