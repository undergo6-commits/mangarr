"""Operational side of the catalog link (the catalog itself never imports this).

Turns what a chapter refresh already fetched into catalog observations,
records them in the background, then writes the series' link column. Order:
catalog first (idempotent), link second, so a failed link write is simply
done again next time. Nothing here may slow down or break the refresh.
"""

from __future__ import annotations

import asyncio
import logging

from .catalog.observations import CACHED, COMPLETE, FAILED, ProviderObs, ReleaseObs, SeriesRef

log = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()
# one recording per series at a time; a newer refresh waits its turn
_locks: dict[int, asyncio.Lock] = {}


def enabled(values: dict[str, str]) -> bool:
    return values.get("catalog_enabled", "false") == "true"


def series_ref(series) -> SeriesRef:
    alt = [t.strip() for t in (getattr(series, "alt_titles", "") or "").splitlines() if t.strip()]
    return SeriesRef(
        local_id=series.id,
        catalog_uuid=getattr(series, "catalog_uuid", None) or None,
        title=series.title or "",
        alt_titles=alt[:50],
        mangaupdates_id=getattr(series, "mangaupdates_id", None),
        anilist_id=getattr(series, "anilist_id", None),
        mangabaka_id=getattr(series, "mangabaka_id", None),
    )


def provider_obs(source_name: str, link, chapters, exc, *, cached: bool,
                 display_name: str = "") -> ProviderObs | None:
    """One source's answer as an observation; None when it wasn't asked."""
    from .jobs.tasks import SourceCoolingDown

    if isinstance(exc, SourceCoolingDown):
        return None
    base = dict(provider_key=source_name, external_series_id=str(link.external_id),
                display_name=display_name, title=link.external_title or "",
                url=link.external_url or "")
    if exc is not None:
        return ProviderObs(outcome=FAILED, error=f"{type(exc).__name__}: {exc}"[:500], **base)
    releases = [
        ReleaseObs(
            external_release_id=str(c.external_id),
            parsed_number=c.number,
            raw_label=getattr(c, "raw_label", None),
            raw_name=getattr(c, "raw_name", None),
            title=c.title or "",
            volume_label=str(c.volume) if c.volume is not None else None,
            provider_order=getattr(c, "provider_order", None),
            language=c.language or "",
            group_name=c.group or "",
            url=c.url or "",
        )
        for c in chapters or []
    ]
    return ProviderObs(outcome=CACHED if cached else COMPLETE, releases=releases, **base)


def schedule(series_id: int, ref: SeriesRef, observations: list[ProviderObs],
             linked: list[tuple[str, str]] | None = None) -> None:
    """Record in the background; the refresh never waits for the catalog."""
    if not observations:
        return
    _spawn(_record(series_id, ref, observations, linked))


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _write_link(series_id: int, series_uuid: str, current: str | None) -> None:
    """Second step of every catalog write: point the series at its catalog
    record. Safe to repeat; a failure is retried on the next write."""
    if series_uuid == current:
        return
    from sqlalchemy import update

    from .db import session_scope
    from .models import Series

    async with session_scope() as session:
        await session.execute(update(Series).where(Series.id == series_id).values(catalog_uuid=series_uuid))
        await session.commit()


async def _record(series_id: int, ref: SeriesRef, observations: list[ProviderObs],
                  linked: list[tuple[str, str]] | None = None) -> str | None:
    from .catalog.service import get_catalog

    lock = _locks.setdefault(series_id, asyncio.Lock())
    try:
        async with lock:
            series_uuid = await get_catalog().record_refresh_linked(ref, observations, linked)
            await _write_link(series_id, series_uuid, ref.catalog_uuid)
            return series_uuid
    except Exception:  # noqa: BLE001 — the catalog must never break refreshes
        log.warning("catalog: recording a refresh failed for series %s", series_id, exc_info=True)
        return None


def linked_entries(series) -> list[tuple[str, str]]:
    return [(sl.source_name, str(sl.external_id)) for sl in series.source_links]


async def drain() -> None:
    """Wait for background recordings (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


# ----------------------------------------------------------------- identity

def identity_decision(series, namespace: str, value, *, replaced: dict | None = None,
                      action: str = "fix-match") -> None:
    """A hand-picked (Fix Match) or hand-confirmed entry becomes a manual
    catalog fact, in the background. Only factual identity: display titles,
    folders and download preferences are never sent."""
    if value in (None, ""):
        return
    _spawn(_identity(series.id, series_ref(series), namespace, str(value), replaced or {}, action))


async def _identity(series_id: int, ref: SeriesRef, namespace: str, value: str,
                    replaced: dict, action: str) -> None:
    from .catalog.service import get_catalog

    lock = _locks.setdefault(series_id, asyncio.Lock())
    try:
        async with lock:
            series_uuid = await get_catalog().record_identity(
                ref, namespace, value, replaced=replaced, action=action)
            await _write_link(series_id, series_uuid, ref.catalog_uuid)
    except Exception:  # noqa: BLE001
        log.warning("catalog: recording the identity decision failed for series %s", series_id,
                    exc_info=True)


# ------------------------------------------------------------- collecting

async def collect_series(series_id: int) -> dict:
    """Ask every linked, enabled source for its chapter list now and record
    the answers (catalog only: chapters, files and downloads are untouched)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from .catalog.service import get_catalog
    from .db import session_scope
    from .jobs.tasks import _bounded, _list_chapters_cached
    from .models import Series
    from .sources import registry

    async with session_scope() as session:
        values = await registry.apply_settings(session)
        series = await session.scalar(
            select(Series).where(Series.id == series_id)
            .options(selectinload(Series.source_links))
        )
        if series is None:
            raise LookupError("series not found")
        links = {sl.source_name: sl for sl in series.source_links}
        linked = linked_entries(series)
        sources = [src for src in registry.enabled_direct_sources(values) if src.name in links]
        ref = series_ref(series)
        title = series.title
    # network outside any database session
    results = await asyncio.gather(*(
        _bounded(src.name, _list_chapters_cached(src, links[src.name].external_id, None, series), title)
        for src in sources
    ))
    observations = [
        obs for name, chapters, exc in results
        if (obs := provider_obs(name, links[name], chapters, exc, cached=False,
                                display_name=registry.display_name(name))) is not None
    ]
    lock = _locks.setdefault(series_id, asyncio.Lock())
    async with lock:
        series_uuid = await get_catalog().record_refresh_linked(ref, observations, linked)
        await _write_link(series_id, series_uuid, ref.catalog_uuid)
    return {
        "series_uuid": series_uuid,
        "sources": [{"source": o.provider_key, "name": o.display_name or o.provider_key,
                     "outcome": o.outcome, "releases": len(o.releases), "error": o.error}
                    for o in observations],
    }


# --------------------------------------------------------------- backfill

BACKFILL_KEY = "backfill_queue"
BACKFILL_PAUSE = 2.0  # seconds between series, on top of each source's own limits
_backfill: dict = {"running": False, "done": 0, "total": 0, "failed": 0, "current": "", "error": "",
                   "cancel": False}


def backfill_progress() -> dict:
    out = {k: v for k, v in _backfill.items() if k != "cancel"}
    try:
        out["remaining_saved"] = len(_saved_queue())
    except Exception:  # noqa: BLE001
        out["remaining_saved"] = 0
    return out


def _saved_queue() -> list[int]:
    import json

    from .catalog.service import get_catalog

    store = get_catalog().store
    with store.read() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (BACKFILL_KEY,)).fetchone()
    return json.loads(row["value"]) if row else []


def _save_queue(queue: list[int]) -> None:
    import json

    from .catalog.service import get_catalog

    with get_catalog().store.write() as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET"
                     " value=excluded.value", (BACKFILL_KEY, json.dumps(queue)))


async def start_backfill(scope: str = "missing") -> dict:
    """Collect every library series with linked sources, one at a time.
    scope: "missing" (not collected yet), "all", or "resume" (the saved
    queue of an interrupted run). The queue is saved after each series, so
    a restart resumes where it stopped."""
    from sqlalchemy import select

    from .db import session_scope
    from .models import Series, SeriesSourceLink

    if _backfill["running"]:
        return backfill_progress()
    if scope == "resume":
        queue = await asyncio.to_thread(_saved_queue)
    else:
        async with session_scope() as session:
            stmt = (select(Series.id).where(Series.deletion_pending.is_(False))
                    .where(Series.id.in_(select(SeriesSourceLink.series_id))).order_by(Series.id))
            if scope == "missing":
                stmt = stmt.where(Series.catalog_uuid.is_(None))
            queue = list((await session.scalars(stmt)).all())
        await asyncio.to_thread(_save_queue, queue)
    _backfill.update(running=True, done=0, total=len(queue), failed=0, current="", error="", cancel=False)
    _spawn(_run_backfill(queue))
    return backfill_progress()


def cancel_backfill() -> dict:
    _backfill["cancel"] = True
    return backfill_progress()


async def _run_backfill(queue: list[int]) -> None:
    try:
        while queue and not _backfill["cancel"]:
            series_id = queue[0]
            _backfill["current"] = str(series_id)
            try:
                await collect_series(series_id)
            except LookupError:
                pass  # deleted meanwhile
            except Exception as exc:  # noqa: BLE001 — one series never stops the run
                _backfill["failed"] += 1
                log.warning("catalog backfill: series %s failed: %s", series_id, exc)
            queue.pop(0)
            _backfill["done"] += 1
            await asyncio.to_thread(_save_queue, queue)
            await asyncio.sleep(BACKFILL_PAUSE)
    except Exception as exc:  # noqa: BLE001
        _backfill["error"] = f"{type(exc).__name__}: {exc}"
        log.exception("catalog backfill stopped")
    finally:
        _backfill.update(running=False, current="")
