"""Fork (PERF-08): System → Performance. Shows numbers Mangarr already
collects (task run times, the last new-chapter check and Catalog check,
web requests per site) plus how much disk the saved data takes. Everything
except the disk sizes is since the last start."""

from __future__ import annotations

import asyncio
import os
import shutil
from urllib.parse import urlparse

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session

router = APIRouter(tags=["system"])

# saved data in the data folder, with what each is for
SAVED_FILES = [
    ("mangarr.db", "Main database"),
    ("catalog/catalog.db", "Catalog"),
    ("catalog/mangabaka.sqlite", "MangaBaka database"),
    ("catalog/mangabaka.index.sqlite", "MangaBaka search index"),
    ("catalog/overview.json", "Saved Catalog results"),
    ("archive-cache.db", "Saved file fingerprints"),
    ("metadata-cache.db", "Saved Wikipedia/Viz chapter lists"),
]


def _storage() -> dict:
    from ..config import config

    files = []
    for name, label in SAVED_FILES:
        path = config.data_dir / name
        size = 0
        # SQLite keeps recent writes in -wal next to the file
        for part in (path, path.with_name(path.name + "-wal")):
            try:
                size += os.stat(part).st_size
            except OSError:
                pass
        files.append({"name": name, "label": label, "bytes": size})
    try:
        usage = shutil.disk_usage(config.data_dir)
        free, total = usage.free, usage.total
    except OSError:
        free = total = None
    return {"files": files, "free_bytes": free, "total_bytes": total}


def _tasks() -> list[dict]:
    from ..jobs import tracking

    out = []
    for task_id, run in tracking.runs.items():
        if not run.history:
            continue
        out.append({
            "id": task_id, "name": tracking.TASK_NAMES.get(task_id, task_id),
            "runs": len(run.history), "running": run.running,
            "last": run.history[-1], "average": round(sum(run.history) / len(run.history), 2),
            "longest": max(run.history), "finished_at": run.finished_at,
        })
    return sorted(out, key=lambda t: -t["average"])


def _site_names(values: dict[str, str]) -> dict[str, str]:
    """Hosts of the user's own servers, named (they're usually bare IPs)."""
    names = {}
    for key, label in (("suwayomi_url", "Suwayomi"), ("kavita_url", "Kavita"),
                       ("qbittorrent_url", "qBittorrent")):
        host = urlparse(values.get(key) or "").hostname
        if host:
            names.setdefault(host, label)
    return names


@router.get("/system/performance")
async def performance(session: AsyncSession = Depends(get_session)):
    from .. import catalog_bridge, request_stats, settings_service
    from ..jobs import tasks

    names = _site_names(await settings_service.get_all(session))
    requests = request_stats.snapshot()
    for window in requests.values():
        for site in (window or {}).get("sites", []):
            site["name"] = names.get(site["site"], "")
    catalog = dict(catalog_bridge._last_pass) if catalog_bridge._last_pass.get("at") else None
    return {
        "monitor": dict(tasks.LAST_PASS) or None,
        "catalog": catalog,
        "tasks": _tasks(),
        "requests": requests,
        "storage": await asyncio.to_thread(_storage),
    }
