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


def schedule(series_id: int, ref: SeriesRef, observations: list[ProviderObs]) -> None:
    """Record in the background; the refresh never waits for the catalog."""
    if not observations:
        return
    task = asyncio.get_running_loop().create_task(_record(series_id, ref, observations))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _record(series_id: int, ref: SeriesRef, observations: list[ProviderObs]) -> None:
    from sqlalchemy import update

    from .catalog.service import get_catalog
    from .db import session_scope
    from .models import Series

    lock = _locks.setdefault(series_id, asyncio.Lock())
    try:
        async with lock:
            series_uuid = await get_catalog().record_refresh(ref, observations)
            if series_uuid != ref.catalog_uuid:
                async with session_scope() as session:
                    await session.execute(
                        update(Series).where(Series.id == series_id)
                        .values(catalog_uuid=series_uuid)
                    )
                    await session.commit()
    except Exception:  # noqa: BLE001 — the catalog must never break refreshes
        log.warning("catalog: recording a refresh failed for series %s", series_id, exc_info=True)


async def drain() -> None:
    """Wait for background recordings (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


async def collect_series(series_id: int) -> dict:
    """Ask every linked, enabled source for its chapter list now and record
    the answers (catalog only: chapters, files and downloads are untouched).
    Used by the series page's "Collect now"; the backfill job reuses it."""
    from sqlalchemy import select, update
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
        series_uuid = await get_catalog().record_refresh(ref, observations)
        if series_uuid != ref.catalog_uuid:
            async with session_scope() as session:
                await session.execute(
                    update(Series).where(Series.id == series_id).values(catalog_uuid=series_uuid))
                await session.commit()
    return {
        "series_uuid": series_uuid,
        "sources": [{"source": o.provider_key, "outcome": o.outcome, "releases": len(o.releases),
                     "error": o.error} for o in observations],
    }
