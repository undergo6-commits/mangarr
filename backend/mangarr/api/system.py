import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import __version__
from ..db import get_session
from ..metadata_issues import manual_archive_lock
from ..models import Chapter, Download, DownloadStatus, RootFolder, Series
from ..schemas import RootFolderIn, RootFolderOut, RootFolderUpdateIn, SystemStatus, WantedItemOut

log = logging.getLogger(__name__)
router = APIRouter(tags=["system"])


@router.get("/system/status", response_model=SystemStatus)
async def system_status(session: AsyncSession = Depends(get_session)):
    series_count = (await session.execute(select(func.count(Series.id)))).scalar_one()
    chapter_count = (
        await session.execute(
            select(func.count(Chapter.id)).where(Chapter.excluded == False)  # noqa: E712
        )
    ).scalar_one()
    downloaded = (
        await session.execute(
            select(func.sum(cast(Chapter.downloaded, Integer))).where(
                Chapter.excluded == False  # noqa: E712
            )
        )
    ).scalar_one() or 0
    queue_count = (
        await session.execute(
            select(func.count(Download.id)).where(
                Download.status.in_(
                    [DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]
                )
            )
        )
    ).scalar_one()
    return SystemStatus(
        version=__version__,
        series_count=series_count,
        chapter_count=chapter_count,
        downloaded_count=int(downloaded),
        queue_count=queue_count,
    )


@router.get("/system/requests")
async def request_counts():
    """Fork (PERF-06): outgoing web requests per site, this hour and since start."""
    from .. import request_stats

    return request_stats.snapshot()


@router.get("/wanted", response_model=list[WantedItemOut])
async def wanted(limit: int = 100, session: AsyncSession = Depends(get_session), offset: int = 0):
    result = await session.execute(
        select(Chapter, Series.title, Series.cover_url)
        .join(Series, Chapter.series_id == Series.id)
        .where(
            Chapter.monitored == True,  # noqa: E712
            Chapter.downloaded == False,  # noqa: E712
            Chapter.excluded == False,  # noqa: E712
            Series.monitored == True,  # noqa: E712
            Series.deletion_pending.is_(False),
        )
        .order_by(Series.title, Series.id, Chapter.number, Chapter.id)
        .offset(offset)
        .limit(limit)
    )
    return [
        WantedItemOut(
            chapter_id=ch.id,
            series_id=ch.series_id,
            series_title=title,
            cover_url=cover,
            number=ch.number,
            volume=ch.volume,
            title=ch.title,
        )
        for ch, title, cover in result.all()
    ]


@router.get("/wanted/page")
async def wanted_page(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    total = await session.scalar(
        select(func.count(Chapter.id)).join(Series).where(
            Chapter.monitored == True, Chapter.downloaded == False,
            Chapter.excluded == False, Series.monitored == True,
            Series.deletion_pending.is_(False),
        )
    )
    return {"items": await wanted(limit, session, offset), "total": total}


def _root_out(folder: RootFolder, values: dict[str, str]) -> RootFolderOut:
    from .. import origin

    out = RootFolderOut.model_validate(folder)
    out.origin_effective = origin.effective(folder, values)
    return out


@router.get("/rootfolders", response_model=list[RootFolderOut])
async def list_root_folders(session: AsyncSession = Depends(get_session)):
    from .. import settings_service

    values = await settings_service.get_all(session)
    result = await session.execute(select(RootFolder).order_by(RootFolder.id))
    return [_root_out(f, values) for f in result.scalars().all()]


@router.post("/rootfolders", response_model=RootFolderOut, status_code=201)
async def add_root_folder(body: RootFolderIn, session: AsyncSession = Depends(get_session)):
    path = Path(body.path).expanduser()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(400, f"Cannot create folder: {exc}") from exc
    folder = RootFolder(path=str(path))
    session.add(folder)
    await session.commit()
    await session.refresh(folder)
    return folder


@router.put("/rootfolders/{folder_id}", response_model=RootFolderOut)
async def update_root_folder(
    folder_id: int, body: RootFolderUpdateIn, session: AsyncSession = Depends(get_session),
):
    """Fork: per-folder naming templates (blank = global) and the series
    types this folder is the default for when adding."""
    from .. import settings_service
    from ..library.naming import SERIES_TYPES

    folder = await session.get(RootFolder, folder_id)
    if folder is None:
        raise HTTPException(404, "Root folder not found")
    templates = {
        key: value.strip() for key, value in (
            ("naming_template", body.naming_template),
            ("naming_template_no_volume", body.naming_template_no_volume),
        ) if value is not None
    }
    try:
        for key, value in templates.items():
            if value:
                settings_service.validate_template(key, value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    for key, value in templates.items():
        setattr(folder, key, value)
    if body.content_types is not None:
        wanted = [t.strip().lower() for t in body.content_types if t.strip()]
        bad = [t for t in wanted if t not in SERIES_TYPES]
        if bad:
            raise HTTPException(422, f"Unknown series type(s): {', '.join(bad)}")
        folder.content_types = ",".join(dict.fromkeys(wanted))
    if body.origin_source is not None:
        from ..sources import registry

        value = body.origin_source.strip()
        if value not in {"", "-"} and value not in registry.DIRECT_SOURCES:
            raise HTTPException(422, f"Unknown source {value!r}")
        folder.origin_source = value
    await session.commit()
    await session.refresh(folder)
    return _root_out(folder, await settings_service.get_all(session))


@router.delete("/rootfolders/{folder_id}", status_code=204)
async def delete_root_folder(folder_id: int, session: AsyncSession = Depends(get_session),
                             force: bool = False):
    async with manual_archive_lock:
        folder = await session.get(RootFolder, folder_id)
        if folder is None:
            raise HTTPException(404, "Root folder not found")
        # Fork: deleting a root used to silently leave its series with no
        # folder (found 2026-12-09: three series downloading nowhere)
        used = await session.scalar(select(func.count()).select_from(Series).where(
            Series.root_folder_id == folder_id))
        if used and not force:
            raise HTTPException(409, {
                "needs_confirm": True, "series": used,
                "message": f"{used} series still use {folder.path}. If you delete it, they are left without "
                           "a root folder and can't download until you give them another one. Move them "
                           "first (Library → select → Edit), or delete it anyway.",
            })
        log.warning("root folder deleted: %s (id %s, %s series left without a root folder)",
                    folder.path, folder_id, used)
        await session.delete(folder)
        await session.commit()
