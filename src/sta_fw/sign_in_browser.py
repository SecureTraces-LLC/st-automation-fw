"""The sign-in browser: the Sign-in profile opened for a person, who signs into each app once.

The dashboard starts it as `python -m sta_fw.sign_in_browser`. It holds the profile lock while
open, so a run cannot copy the profile's sessions while a person is still signing in.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from pathlib import Path

from playwright.sync_api import BrowserContext, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from sta_fw.browser_modes import (
    checked_profile_folder,
    profile_in_use_message,
    profile_lock,
    profile_snapshot,
    restore_profile_cookies,
)

EXIT_CLOSED = 0
EXIT_IN_USE = 3
EXIT_FAILED = 4
# How often the open browser's sessions are copied, so closing it loses at most this much.
SNAPSHOT_EVERY_MS = 2_000


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m sta_fw.sign_in_browser")
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--channel", default=None)
    parser.add_argument("--url", action="append", default=[])
    return parser.parse_args(argv)


def _keep_snapshots(context: BrowserContext, root: Path) -> None:
    """Copies the sessions until the person closes the browser window."""
    last: bytes | None = None
    while True:
        try:
            with contextlib.suppress(OSError):
                # A copy that cannot be written now (a full disk) is tried again next time.
                last = profile_snapshot(context, root, previous=last)
            context.wait_for_event("close", timeout=SNAPSHOT_EVERY_MS)
            return
        except PlaywrightTimeoutError:
            continue
        except PlaywrightError:
            # The window closed during the copy.
            return


def run(root: Path, urls: Sequence[str], channel: str | None) -> int:
    with profile_lock(root) as locked:
        if not locked:
            print(profile_in_use_message(), file=sys.stderr)
            return EXIT_IN_USE
        try:
            profile = checked_profile_folder(root)
        except OSError as exc:
            print(
                f"The sign-in profile folder cannot be used ({type(exc).__name__})", file=sys.stderr
            )
            return EXIT_FAILED
        with sync_playwright() as pw:
            try:
                context = pw.chromium.launch_persistent_context(
                    str(profile), channel=channel, headless=False, no_viewport=True
                )
            except PlaywrightError as exc:
                print(f"The sign-in browser could not start: {exc.message}", file=sys.stderr)
                return EXIT_FAILED
            try:
                restore_profile_cookies(context, root)
                pages = list(context.pages)
                for index, url in enumerate(urls):
                    page = pages[index] if index < len(pages) else context.new_page()
                    with contextlib.suppress(PlaywrightError):
                        page.goto(url, wait_until="commit")
                _keep_snapshots(context, root)
            finally:
                with contextlib.suppress(PlaywrightError):
                    context.close()
    return EXIT_CLOSED


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(sys.argv[1:] if argv is None else argv)
    return run(args.root, args.url, args.channel)


if __name__ == "__main__":
    raise SystemExit(main())
