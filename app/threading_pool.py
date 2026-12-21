from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

# Use at most half the available CPU threads (clamped to 2..4) so the machine stays responsive.
MAX_WORKERS = max(2, min(4, (os.cpu_count() or 4) // 2))

_POOL: ThreadPoolExecutor | None = None


def get_worker_pool() -> ThreadPoolExecutor:
    global _POOL
    if _POOL is None:
        _POOL = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="gpx-worker")
    return _POOL


def shutdown_worker_pool() -> None:
    global _POOL
    if _POOL is not None:
        _POOL.shutdown(wait=False, cancel_futures=True)
        _POOL = None
