"""Fork: separate thread pools, so slow work of one kind can't starve another.

Python's default pool is "CPU cores + 4" threads (6 on a 2-core VM) and
everything blocking shared it: archive reads and writes, folder scans,
health probes, folder-size walks. A few stalled SMB calls could leave a
metadata fix waiting behind them with no visible reason.

- the default pool (asyncio.to_thread, run_file_work): library file work —
  archive reads/writes, scans, ownership checks; enlarged because that work
  waits on the network share, not the CPU;
- PROBES: health and disk-space checks. A hung mount only ties up these;
- BACKGROUND: long optional jobs (folder-size measuring).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

DEFAULT_WORKERS = 16
PROBES = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mangarr-probe")
BACKGROUND = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mangarr-background")


def install_default_pool(loop: asyncio.AbstractEventLoop | None = None) -> None:
    loop = loop or asyncio.get_running_loop()
    loop.set_default_executor(
        ThreadPoolExecutor(max_workers=DEFAULT_WORKERS, thread_name_prefix="mangarr-file")
    )


async def run_in(pool: ThreadPoolExecutor, fn, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(pool, partial(fn, *args, **kwargs))
