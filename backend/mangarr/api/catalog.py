"""Fork: Mangarr Catalog API (Settings -> Catalog, series page -> Chapter sources)."""

from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import catalog_bridge, settings_service
from ..catalog.queries import ROW_FILTERS
from ..catalog.service import get_catalog
from ..db import get_session
from ..models import Chapter, Series

router = APIRouter(prefix="/catalog", tags=["catalog"])

_jobs: set[asyncio.Task] = set()


def _background(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)


@router.get("/status")
async def catalog_status(session: AsyncSession = Depends(get_session)):
    values = await settings_service.get_all(session)
    linked = (await session.execute(
        select(Series.id).where(Series.catalog_uuid.is_not(None)))).all()
    data = await get_catalog().status()
    return {"enabled": catalog_bridge.enabled(values), "linked_series": len(linked), **data}


@router.post("/mangabaka/download")
async def mangabaka_download():
    """Download tonight's dump from MangaBaka (runs in the background;
    poll /catalog/status for mangabaka_import)."""
    _background(get_catalog().import_mangabaka())
    await asyncio.sleep(0)
    return get_catalog().status_import()


@router.post("/mangabaka/import-file")
async def mangabaka_import_file():
    """Import the dump placed in <data>/catalog/staging/manual/."""
    _background(get_catalog().import_mangabaka_manual())
    await asyncio.sleep(0)
    return get_catalog().status_import()


@router.get("/mangabaka/inspect")
async def mangabaka_inspect():
    return await get_catalog().inspect_mangabaka()


@router.get("/mangabaka/lookup")
async def mangabaka_lookup(mangaupdates_id: int | None = None, title: str | None = None):
    """Check the local snapshot: by MangaUpdates ID and/or exact title."""
    reader = get_catalog().snapshot
    if not reader.available():
        raise HTTPException(404, "No MangaBaka snapshot imported")

    def run():
        out: dict = {}
        if mangaupdates_id:
            ids = reader.ids_for("mangaupdates", mangaupdates_id)
            out["by_mangaupdates"] = [
                {"id": i, "title": (reader.record(i, follow_merges=False) or {}).get("title")} for i in ids]
        if title:
            out["by_title"] = reader.search_title(title)
        return out

    return await asyncio.to_thread(run)


@router.post("/series/{series_id}/collect")
async def collect_series(series_id: int, session: AsyncSession = Depends(get_session)):
    """Ask every linked source for its chapter list now and record it.
    Catalog only: chapters, files and downloads are untouched."""
    values = await settings_service.get_all(session)
    if not catalog_bridge.enabled(values):
        raise HTTPException(409, "Turn the catalog on first (Settings -> Catalog)")
    try:
        return await catalog_bridge.collect_series(series_id)
    except LookupError:
        raise HTTPException(404, "Series not found") from None


@router.get("/series/{series_id}/chapters")
async def series_chapters(
    series_id: int,
    filter: str = Query("all"),
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),
):
    """Chapter rows x source columns, plus each row's Mangarr chapter matched
    by number. That match is only a guess until mappings are confirmed
    (Batch 2), and a number two labels share ("1.1" and "1.10") is flagged."""
    if filter not in ROW_FILTERS:
        raise HTTPException(422, f"filter must be one of {', '.join(ROW_FILTERS)}")
    values = await settings_service.get_all(session)
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    base = {"enabled": catalog_bridge.enabled(values), "series_id": series_id}
    if not series.catalog_uuid:
        return {**base, "linked": False}
    matrix = await get_catalog().matrix(series.catalog_uuid, row_filter=filter,
                                        offset=offset, limit=limit)
    if matrix is None:
        return {**base, "linked": False}

    chapters = (await session.scalars(
        select(Chapter).where(Chapter.series_id == series_id))).all()
    by_number = {c.number: c for c in chapters}
    numbers_seen: dict[float, int] = {}
    for row in matrix["rows"]:
        number = _as_float(row["label"])
        if number is not None:
            numbers_seen[number] = numbers_seen.get(number, 0) + 1
    for row in matrix["rows"]:
        number = _as_float(row["label"])
        chapter = by_number.get(number) if number is not None else None
        row["mangarr"] = None if chapter is None else {
            "id": chapter.id,
            "number": chapter.number,
            "downloaded": chapter.downloaded,
            "monitored": chapter.monitored,
            "excluded": chapter.excluded,
            "match": "ambiguous" if numbers_seen.get(number, 0) > 1 else "number",
        }
    return {**base, "linked": True, **matrix}


def _as_float(label: str) -> float | None:
    try:
        return float(Decimal(label))
    except (InvalidOperation, ValueError):
        return None
