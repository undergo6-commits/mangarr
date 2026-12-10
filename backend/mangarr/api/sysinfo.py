"""Fork: System pages — status/health, disk space, tasks, logs, blocklist,
statistics."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import Integer, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import health, logbuffer
from ..config import config
from ..db import get_session
from ..jobs import tasks, tracking
from ..jobs.scheduler import scheduler
from ..models import Chapter, Download, DownloadStatus, HistoryEvent, RootFolder, Series
from .queue import _remove_downloads

router = APIRouter(tags=["system-extra"])


# ---- health / disk ---------------------------------------------------------

class CheckOut(BaseModel):
    level: str
    source: str
    message: str
    help: str


class DiskOut(BaseModel):
    path: str
    label: str
    total: int
    free: int
    available: bool
    error: str


@router.get("/system/health", response_model=list[CheckOut])
async def get_health(session: AsyncSession = Depends(get_session)):
    return [CheckOut(**vars(check)) for check in await health.run_checks(session)]


@router.post("/system/health/recheck", response_model=list[CheckOut])
async def recheck_health(session: AsyncSession = Depends(get_session)):
    health.clear_probe_cache()
    return [CheckOut(**vars(check)) for check in await health.run_checks(session, fresh=True)]


@router.get("/system/diskspace", response_model=list[DiskOut])
async def get_disk_space(session: AsyncSession = Depends(get_session)):
    return [DiskOut(**vars(disk)) for disk in await health.disk_space(session)]


@router.post("/system/sources/{name}/retry", status_code=204)
async def retry_source(name: str):
    """End a source's failure cooldown now."""
    tasks._source_retry_at.pop(name, None)


# ---- tasks ---------------------------------------------------------------

class TaskOut(BaseModel):
    id: str
    name: str
    interval: str
    next_run: datetime | None
    last_started: datetime | None
    last_finished: datetime | None
    last_duration: float | None
    last_error: str
    running: bool


def _interval(job) -> str:
    seconds = getattr(job.trigger, "interval", None)
    if seconds is None:
        return "—"
    total = int(seconds.total_seconds())
    if total % 3600 == 0:
        return f"every {total // 3600} h"
    if total % 60 == 0:
        return f"every {total // 60} min"
    return f"every {total} s"


@router.get("/system/tasks", response_model=list[TaskOut])
async def list_tasks():
    out = []
    jobs = {job.id: job for job in scheduler.get_jobs()} if scheduler.running else {}
    for task_id in [*jobs, *tracking.manual_ids()]:
        job = jobs.get(task_id)
        run = tracking.runs.get(task_id, tracking.TaskRun())
        out.append(TaskOut(
            id=task_id,
            name=tracking.TASK_NAMES.get(task_id, task_id),
            interval=_interval(job) if job else "on demand",
            next_run=job.next_run_time if job else None,
            last_started=run.started_at,
            last_finished=run.finished_at,
            last_duration=run.duration,
            last_error=run.error,
            running=run.running,
        ))
    return out


@router.post("/system/tasks/{task_id}/run", status_code=202)
async def run_task(task_id: str):
    if task_id in tracking.manual_ids():
        if not tracking.start_manual(task_id):
            raise HTTPException(409, "That task is already running")
        return {"detail": "started"}
    job = scheduler.get_job(task_id) if scheduler.running else None
    if job is None:
        raise HTTPException(404, "Task not found")
    run = tracking.runs.get(task_id)
    if run is not None and run.running:
        raise HTTPException(409, "That task is already running")
    job.modify(next_run_time=datetime.now(timezone.utc))
    return {"detail": "started"}


# ---- logs ----------------------------------------------------------------

class LogOut(BaseModel):
    id: int
    time: datetime
    level: str
    logger: str
    message: str
    exception: str


@router.get("/system/logs", response_model=list[LogOut])
async def get_logs(
    level: str = Query("INFO"),
    q: str = Query(""),
    limit: int = Query(500, ge=1, le=5000),
    before_id: int | None = Query(None),
):
    return [LogOut(**vars(entry)) for entry in logbuffer.query(level, q, limit, before_id)]


@router.get("/system/logs/file")
async def download_log_file():
    path = logbuffer.log_dir(config.data_dir) / "mangarr.log"
    if not path.is_file():
        raise HTTPException(404, "No log file yet")
    return FileResponse(path, media_type="text/plain", filename="mangarr.log")


# ---- blocklist -----------------------------------------------------------

class BlockOut(BaseModel):
    id: int
    series_id: int | None
    series_title: str
    chapter_number: float | None
    source_name: str
    kind: str
    title: str
    error: str
    transient: bool
    failed_at: datetime
    expires_at: datetime


class SourceCooldownOut(BaseModel):
    source_name: str
    minutes_left: int


class BlocklistOut(BaseModel):
    items: list[BlockOut]
    cooldowns: list[SourceCooldownOut]
    total: int = 0
    by_source: dict[str, int] = {}


BLOCKLIST_SHOWN = 1000


class ClearAllIn(BaseModel):
    source_name: str | None = None
    error_contains: str | None = None


class ClearIn(BaseModel):
    ids: list[int]


@router.get("/system/blocklist", response_model=BlocklistOut)
async def get_blocklist(session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)
    by_source = dict((await session.execute(
        select(Download.source_name, func.count(Download.id))
        .where(tasks.failed_grab_blocks(now, include_series=True))
        .group_by(Download.source_name)
    )).all())
    rows = (await session.execute(
        select(Download, Series.title, Chapter.number)
        .outerjoin(Series, Series.id == Download.series_id)
        .outerjoin(Chapter, Chapter.id == Download.chapter_id)
        .where(tasks.failed_grab_blocks(now, include_series=True))
        .order_by(Download.updated_at.desc())
        .limit(BLOCKLIST_SHOWN)
    )).all()
    items = []
    for dl, title, number in rows:
        failed_at = dl.updated_at if dl.updated_at.tzinfo else dl.updated_at.replace(tzinfo=timezone.utc)
        window = tasks.TRANSIENT_GRAB_RETRY_AFTER if dl.transient_error else tasks.FAILED_GRAB_RETRY_AFTER
        items.append(BlockOut(
            id=dl.id, series_id=dl.series_id, series_title=title or "", chapter_number=number,
            source_name=dl.source_name, kind=dl.kind.value, title=dl.title, error=dl.error,
            transient=dl.transient_error, failed_at=failed_at, expires_at=failed_at + window,
        ))
    cooldowns = [
        SourceCooldownOut(source_name=name, minutes_left=max(1, round((at - time.monotonic()) / 60)))
        for name, at in sorted(tasks._source_retry_at.items()) if at > time.monotonic()
    ]
    return BlocklistOut(items=items, cooldowns=cooldowns,
                        total=sum(by_source.values()), by_source=by_source)


@router.post("/system/blocklist/clear-all")
async def clear_blocklist_all(body: ClearAllIn, session: AsyncSession = Depends(get_session)):
    """Fork: unblock everything (optionally one source, or errors containing
    some text) server-side, for blocklists too big to select in the browser."""
    now = datetime.now(timezone.utc)
    query = select(Download.id).where(tasks.failed_grab_blocks(now, include_series=True))
    if body.source_name:
        query = query.where(Download.source_name == body.source_name)
    if body.error_contains:
        query = query.where(Download.error.contains(body.error_contains))
    ids = list((await session.scalars(query)).all())
    cleared = 0
    for start in range(0, len(ids), 500):
        cleared += await _remove_downloads(session, ids[start:start + 500])
    return {"cleared": cleared}


@router.post("/system/blocklist/clear")
async def clear_blocklist(body: ClearIn, session: AsyncSession = Depends(get_session)):
    """Unblock failed releases so the next monitor pass may retry them (the
    same as removing a failed item from the queue)."""
    if not body.ids:
        raise HTTPException(422, "No ids given")
    return {"cleared": await _remove_downloads(session, body.ids)}


# ---- statistics ----------------------------------------------------------

class RootStatOut(BaseModel):
    id: int
    path: str
    series: int
    chapters_downloaded: int
    size_bytes: int | None
    files: int | None


class SourceStatOut(BaseModel):
    source_name: str
    imported_30d: int
    failed_30d: int
    chapters_on_disk: int


class StatsOut(BaseModel):
    series_total: int
    series_by_status: dict[str, int]
    series_monitored: int
    chapters_total: int
    chapters_downloaded: int
    chapters_missing_monitored: int
    imported_7d: int
    imported_30d: int
    roots: list[RootStatOut]
    sources: list[SourceStatOut]
    sizes_calculated_at: datetime | None
    sizes_running: bool


_sizes: dict[str, tuple[int, int]] = {}
_sizes_at: datetime | None = None
_sizes_task: asyncio.Task | None = None


@router.get("/system/stats", response_model=StatsOut)
async def get_stats(session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)
    live = Series.deletion_pending.is_(False)
    series_total = (await session.execute(select(func.count(Series.id)).where(live))).scalar_one()
    series_monitored = (await session.execute(
        select(func.count(Series.id)).where(live, Series.monitored.is_(True))
    )).scalar_one()
    by_status = {
        (status.value if hasattr(status, "value") else str(status)): count
        for status, count in (await session.execute(
            select(Series.status, func.count(Series.id)).where(live).group_by(Series.status)
        )).all()
    }
    downloaded = cast(Chapter.downloaded, Integer)
    chapters = (await session.execute(
        select(
            func.count(Chapter.id),
            func.coalesce(func.sum(downloaded), 0),
            func.coalesce(func.sum(case(
                (Chapter.monitored.is_(True) & Chapter.downloaded.is_(False), 1), else_=0,
            )), 0),
        ).join(Series, Series.id == Chapter.series_id).where(live, Chapter.excluded.is_(False))
    )).one()

    def imported_since(days: int):
        return select(func.count(HistoryEvent.id)).where(
            HistoryEvent.event == "imported", HistoryEvent.created_at >= now - timedelta(days=days),
        )
    imported_7d = (await session.execute(imported_since(7))).scalar_one()
    imported_30d = (await session.execute(imported_since(30))).scalar_one()

    roots = []
    for root, series_count, chapter_count in (await session.execute(
        select(
            RootFolder,
            func.count(func.distinct(Series.id)),
            func.coalesce(func.sum(downloaded), 0),
        )
        .outerjoin(Series, (Series.root_folder_id == RootFolder.id) & live)
        .outerjoin(Chapter, (Chapter.series_id == Series.id) & Chapter.excluded.is_(False))
        .group_by(RootFolder.id)
        .order_by(RootFolder.path)
    )).all():
        size = _sizes.get(root.path)
        roots.append(RootStatOut(
            id=root.id, path=root.path, series=series_count, chapters_downloaded=int(chapter_count),
            size_bytes=size[0] if size else None, files=size[1] if size else None,
        ))

    month = now - timedelta(days=30)
    imported = dict((await session.execute(
        select(HistoryEvent.source_name, func.count(HistoryEvent.id))
        .where(HistoryEvent.event == "imported", HistoryEvent.created_at >= month)
        .group_by(HistoryEvent.source_name)
    )).all())
    failed = dict((await session.execute(
        select(Download.source_name, func.count(Download.id))
        .where(Download.status == DownloadStatus.FAILED, Download.updated_at >= month,
               Download.error != tasks.REMOVED_BY_USER)
        .group_by(Download.source_name)
    )).all())
    on_disk = dict((await session.execute(
        select(Chapter.file_source, func.count(Chapter.id))
        .where(Chapter.downloaded.is_(True), Chapter.file_source != "")
        .group_by(Chapter.file_source)
    )).all())
    names = sorted(set(imported) | set(failed) | set(on_disk), key=lambda n: -on_disk.get(n, 0))
    sources = [
        SourceStatOut(
            source_name=name or "(unknown)", imported_30d=imported.get(name, 0),
            failed_30d=failed.get(name, 0), chapters_on_disk=on_disk.get(name, 0),
        )
        for name in names
    ]
    return StatsOut(
        series_total=series_total, series_by_status=by_status, series_monitored=series_monitored,
        chapters_total=chapters[0], chapters_downloaded=int(chapters[1]),
        chapters_missing_monitored=int(chapters[2]),
        imported_7d=imported_7d, imported_30d=imported_30d,
        roots=roots, sources=sources,
        sizes_calculated_at=_sizes_at,
        sizes_running=_sizes_task is not None and not _sizes_task.done(),
    )


@router.post("/system/stats/sizes", status_code=202)
async def calculate_sizes(session: AsyncSession = Depends(get_session)):
    """Walk every root folder to total its size (slow over SMB; runs in the
    background and the statistics page polls for the result)."""
    global _sizes_task
    if _sizes_task is not None and not _sizes_task.done():
        return {"detail": "already running"}
    paths = list((await session.scalars(select(RootFolder.path))).all())

    async def run() -> None:
        global _sizes, _sizes_at
        from ..workers import BACKGROUND, run_in

        _sizes = await run_in(BACKGROUND, health.library_size, paths)
        _sizes_at = datetime.now(timezone.utc)

    _sizes_task = asyncio.create_task(run(), name="library-sizes")
    return {"detail": "started"}



# ---- chapter cleanup (fork) ----------------------------------------------

class CleanupRemoveIn(BaseModel):
    series_ids: list[int] | None = None


@router.get("/system/cleanup")
async def get_cleanup():
    from ..jobs import chapter_cleanup

    return chapter_cleanup.snapshot()


@router.post("/system/cleanup/scan", status_code=202)
async def start_cleanup_scan():
    if not tracking.start_manual("chapter_cleanup"):
        raise HTTPException(409, "A cleanup scan is already running")
    return {"detail": "started"}


@router.post("/system/cleanup/remove")
async def cleanup_remove(body: CleanupRemoveIn):
    from ..jobs import chapter_cleanup

    if chapter_cleanup.state["running"]:
        raise HTTPException(409, "Wait for the scan to finish")
    return {"removed": await chapter_cleanup.remove(body.series_ids)}


# ---- missing whole chapters (fork) ---------------------------------------

@router.get("/system/chapter-repair")
async def get_chapter_repair():
    from ..jobs import chapter_repair

    return chapter_repair.snapshot()


@router.post("/system/chapter-repair/scan", status_code=202)
async def start_chapter_repair_scan():
    from ..jobs import chapter_repair

    if chapter_repair.state["applying"] or not tracking.start_manual("chapter_repair"):
        raise HTTPException(409, "A missing-chapter scan or apply is already running")
    return {"detail": "started"}


@router.post("/system/chapter-repair/apply", status_code=202)
async def apply_chapter_repair(body: CleanupRemoveIn):
    from ..jobs import chapter_repair

    if not chapter_repair.start_apply(body.series_ids):
        raise HTTPException(409, "Wait for the scan or the current apply to finish")
    return {"detail": "started"}


# ---- rename library (fork) ------------------------------------------------

@router.get("/system/library-rename")
async def get_library_rename():
    from ..jobs import library_rename

    return library_rename.snapshot()


@router.get("/system/library-rename/series/{series_id}")
async def get_library_rename_series(series_id: int):
    from ..jobs import library_rename

    items = library_rename.series_items(series_id)
    if items is None:
        raise HTTPException(404, "This series has nothing to rename in the current preview")
    return items


@router.post("/system/library-rename/scan", status_code=202)
async def start_library_rename_scan():
    from ..jobs import library_rename

    if library_rename.state["applying"] or not tracking.start_manual("library_rename"):
        raise HTTPException(409, "A rename preview or rename is already running")
    return {"detail": "started"}


@router.post("/system/library-rename/apply", status_code=202)
async def apply_library_rename(body: CleanupRemoveIn):
    from ..jobs import library_rename

    if not library_rename.start_apply(body.series_ids):
        raise HTTPException(409, "Wait for the preview or the current rename to finish")
    return {"detail": "started"}


# ---- retired source cleanup (fork) -----------------------------------------

class RetiredScanIn(BaseModel):
    source_name: str


@router.get("/system/retired-sources")
async def list_retired_sources():
    from ..jobs import source_purge

    return {"sources": await source_purge.retired_sources(), "state": source_purge.snapshot()}


@router.post("/system/retired-sources/scan", status_code=202)
async def scan_retired_source(body: RetiredScanIn):
    from ..jobs import source_purge

    names = {s["name"] for s in await source_purge.retired_sources()}
    if body.source_name not in names:
        raise HTTPException(422, "Only a source that is turned off can be cleaned up")
    if not source_purge.start_scan(body.source_name):
        raise HTTPException(409, "A retired-source scan or cleanup is already running")
    return {"detail": "started"}


@router.post("/system/retired-sources/apply", status_code=202)
async def apply_retired_source(body: CleanupRemoveIn):
    from ..jobs import source_purge

    if not source_purge.start_apply(body.series_ids):
        raise HTTPException(409, "Wait for the scan or the current cleanup to finish")
    return {"detail": "started"}


@router.post("/system/cleanup/series/{series_id}/delete-files")
async def cleanup_delete_files(series_id: int):
    from ..jobs import chapter_cleanup

    if chapter_cleanup.state["running"]:
        raise HTTPException(409, "Wait for the scan to finish")
    return {"deleted": await chapter_cleanup.delete_files(series_id)}
