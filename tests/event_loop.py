from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any


def run_on_own_thread[T](coroutine: Coroutine[Any, Any, T]) -> T:
    # A session browser fixture keeps Playwright's loop running on the test thread, where
    # asyncio.run is refused, so the coroutine gets a thread and a loop of its own.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()
