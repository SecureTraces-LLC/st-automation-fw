"""Command-line entry point for running the local dashboard (`python -m sta_fw.dashboard`)."""

from __future__ import annotations

import argparse
import socket
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path

from sta_fw.dashboard.app import run_dashboard
from sta_fw.dashboard.guard import MAX_PORT, MIN_PORT
from sta_fw.dashboard.upgrade_guard import start_problem


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _parse_port(raw: str) -> int:
    try:
        port = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer") from None
    if port != 0 and not (MIN_PORT <= port <= MAX_PORT):
        raise argparse.ArgumentTypeError(f"port must be 0 or between {MIN_PORT} and {MAX_PORT}")
    return port


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m sta_fw.dashboard",
        description="Run the local st-automation-fw dashboard.",
    )
    parser.add_argument(
        "--project",
        type=Path,
        default=Path.cwd(),
        help="Path to the automation project folder (default: current directory)",
    )
    parser.add_argument(
        "--port",
        type=_parse_port,
        default=0,
        help="TCP port on 127.0.0.1 (0 picks a free port, or 1024 to 65535)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the dashboard in a browser window",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    project_root: Path = args.project.resolve()
    running, problem = start_problem(project_root)
    if problem is not None:
        print(problem, file=sys.stderr, flush=True)
        raise SystemExit(1)
    if running is not None:
        print(f"The dashboard for this project is already open: {running.url}", flush=True)
        if not args.no_browser:
            webbrowser.open(running.url)
        return
    port: int = pick_free_port() if args.port == 0 else args.port
    print(f"Dashboard listening on http://127.0.0.1:{port}/", flush=True)
    try:
        run_dashboard(project_root, port, open_browser=not args.no_browser)
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
