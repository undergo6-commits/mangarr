"""Fork (PERF-08): System → Performance. Shows numbers Mangarr already
collects: task run times, the last new-chapter check and Catalog check and
web requests per site (since the last start); chapters grabbed, imported,
failed and released per day/week/month and per-source failures, timeouts and
pauses (saved, so they survive restarts); and how much disk the saved data
takes."""

from __future__ import annotations

import asyncio
import os
import shutil
from datetime import datetime, timedelta, timezone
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


WINDOWS = (("day", 1), ("week", 7), ("month", 30))


async def _activity(session: AsyncSession) -> dict:
    """Chapters grabbed/imported/failed (from History, so within its
    retention) and released (known release dates), per rolling window."""
    from sqlalchemy import func, select

    from ..models import Chapter, HistoryEvent

    now = datetime.now(timezone.utc)
    out = {}
    for label, days in WINDOWS:
        since = now - timedelta(days=days)
        counts = dict((await session.execute(
            select(HistoryEvent.event, func.count()).where(
                HistoryEvent.created_at >= since,
                HistoryEvent.event.in_(("grabbed", "imported", "failed")),
            ).group_by(HistoryEvent.event))).all())
        released = (await session.execute(select(func.count(Chapter.id)).where(
            Chapter.released_at >= since, Chapter.released_at <= now))).scalar_one()
        out[label] = {"grabbed": counts.get("grabbed", 0), "imported": counts.get("imported", 0),
                      "failed": counts.get("failed", 0), "released": released}
    return out


async def _sources(session: AsyncSession) -> list[dict]:
    """Per source, last 7 days: downloads, failures, timeouts and pauses."""
    from sqlalchemy import func, select

    from ..jobs import tasks
    from ..models import HistoryEvent, SourceHealth, SourcePause
    from ..sources import registry

    since = datetime.now(timezone.utc) - timedelta(days=7)
    rows: dict[str, dict] = {}

    def row(name: str) -> dict:
        return rows.setdefault(name, {
            "source": name, "imported": 0, "failed": 0, "calls": 0, "timeouts": 0,
            "pauses": 0, "paused_minutes": 0.0, "paused_now": False})

    for name, event, count in (await session.execute(
            select(HistoryEvent.source_name, HistoryEvent.event, func.count()).where(
                HistoryEvent.created_at >= since, HistoryEvent.source_name != "",
                HistoryEvent.event.in_(("imported", "failed")),
            ).group_by(HistoryEvent.source_name, HistoryEvent.event))).all():
        row(name)[event] = count
    for health in (await session.execute(select(SourceHealth))).scalars():
        if health.calls:
            r = row(health.source_name)
            r["calls"], r["timeouts"] = health.calls, health.timeouts or 0
    for name, count, minutes in (await session.execute(
            select(SourcePause.source_name, func.count(), func.sum(SourcePause.minutes)).where(
                SourcePause.started_at >= since).group_by(SourcePause.source_name))).all():
        r = row(name)
        r["pauses"], r["paused_minutes"] = count, round(minutes or 0.0)
    for name in rows:
        rows[name]["paused_now"] = tasks._source_cooling_down(name)
        rows[name]["name"] = "Suwayomi (whole server)" if name == "suwayomi" else registry.display_name(name)
    return sorted(rows.values(), key=lambda r: (-(r["failed"] + r["timeouts"] + r["pauses"]), r["name"]))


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
        "activity": await _activity(session),
        "sources": await _sources(session),
    }
