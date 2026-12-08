import logging
from typing import Annotated
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, case, func, not_, or_, select, update
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..download.qbittorrent import QbtClient
from ..jobs.tasks import (
    REMOVED_BY_USER,
    DownloadCancelled,
    _direct_parallel_limit,
    active_direct_count,
    queue_paused,
    enqueue_direct,
    enqueue_torrent,
    failed_grab_blocks,
    magnet_btih_hex,
    queue_source_fallback,
    submit_torrent,
)
from ..models import (
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    Series,
    Setting,
)
from ..schemas import (
    GrabIn, HistoryOut, QueueItemOut, QueueRemoveIn, QueueRemoveOut, QueueStateOut,
)
from .. import settings_service
from ..sources import registry

log = logging.getLogger(__name__)

router = APIRouter(tags=["queue"])

QUEUE_LIMIT_DEFAULT = 500  # what the Activity page asks for
QUEUE_LIMIT_MAX = 5_000

ACTIVE = [DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]

# failed downloads stay visible in the queue this long — otherwise a failure
# silently disappears from Activity and looks like the grab never happened
FAILED_VISIBLE_FOR = timedelta(hours=48)


def _superseded():
    """Fork: a failure stops being shown once a newer download of the same
    chapter exists (a retry or another source) or the chapter got imported.
    Its row, and so its block on that source, stays."""
    newer = aliased(Download)
    replaced = select(newer.id).where(
        newer.chapter_id == Download.chapter_id,
        newer.id > Download.id,
        or_(newer.status != DownloadStatus.FAILED, newer.error != REMOVED_BY_USER),
    ).exists()
    imported = select(Chapter.id).where(
        Chapter.id == Download.chapter_id, Chapter.downloaded.is_(True),
    ).exists()
    return and_(
        Download.status == DownloadStatus.FAILED,
        Download.chapter_id.is_not(None),
        or_(replaced, imported),
    )


def _visible(now: datetime):
    failed_cutoff = now - FAILED_VISIBLE_FOR
    return and_(or_(
            Download.status.in_(ACTIVE),
            # user-removed items also carry FAILED, but hiding them is the
            # entire point of removal — only real failures stay visible
            and_(
                Download.status == DownloadStatus.FAILED,
                Download.error != REMOVED_BY_USER,
                Download.updated_at >= failed_cutoff,
            ),
            # ...and for as long as it keeps the monitor from retrying that
            # chapter on that source, however long that is
            failed_grab_blocks(now, include_series=True),
        ), not_(_superseded()))


@router.get("/queue", response_model=list[QueueItemOut])
async def get_queue(
    session: AsyncSession = Depends(get_session),
    limit: Annotated[int, Query(ge=1, le=QUEUE_LIMIT_MAX)] = QUEUE_LIMIT_DEFAULT,
    series_id: int | None = None,
):
    """Fork: `limit` (running and queued first, then the newest failures)
    and `series_id` keep large queues cheap to poll.

    Review M-09: there is always a limit, so a huge queue can't be loaded
    into memory by one request. Bulk actions work server-side
    (remove-matching) and don't need every row here."""
    now = datetime.now(timezone.utc)
    query = (
        select(Download, Series.title)
        .outerjoin(Series, Download.series_id == Series.id)
        .where(_visible(now))
    )
    if series_id is not None:
        query = query.where(Download.series_id == series_id)
    rank = case(
        (Download.status.in_([DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]), 0),
        (Download.status == DownloadStatus.QUEUED, 1),
        else_=2,
    )
    query = query.order_by(rank, case((rank == 2, -Download.id), else_=Download.id)).limit(limit)
    result = await session.execute(query)
    items = []
    for dl, series_title in result.all():
        out = QueueItemOut.model_validate(dl)
        out.series_title = series_title or ""
        items.append(out)
    return items


class QueueSummaryOut(BaseModel):
    total: int
    queued: int
    downloading: int
    failed: int
    by_source: dict[str, dict[str, int]]


@router.get("/queue/summary", response_model=QueueSummaryOut)
async def queue_summary(session: AsyncSession = Depends(get_session)):
    """Fork: counts for the sidebar badge and the Activity header."""
    rows = (await session.execute(
        select(Download.source_name, Download.status, func.count(Download.id))
        .where(_visible(datetime.now(timezone.utc)))
        .group_by(Download.source_name, Download.status)
    )).all()
    out = QueueSummaryOut(total=0, queued=0, downloading=0, failed=0, by_source={})
    for source, status, count in rows:
        key = ("downloading" if status in (DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING)
               else "queued" if status == DownloadStatus.QUEUED else "failed")
        setattr(out, key, getattr(out, key) + count)
        out.total += count
        bucket = out.by_source.setdefault(source or "", {"queued": 0, "downloading": 0, "failed": 0})
        bucket[key] += count
    return out


class RemoveMatchingIn(BaseModel):
    status: str  # "failed" | "queued"
    source_name: str | None = None
    error_contains: str | None = None


@router.post("/queue/remove-matching", response_model=QueueRemoveOut)
async def remove_matching(body: RemoveMatchingIn, session: AsyncSession = Depends(get_session)):
    """Fork: remove every visible failed (or queued) direct download, optionally
    from one source or with an error containing some text, without sending
    tens of thousands of ids from the browser."""
    if body.status not in {"failed", "queued"}:
        raise HTTPException(422, "status must be failed or queued")
    now = datetime.now(timezone.utc)
    query = select(Download.id).where(_visible(now), Download.kind == DownloadKind.DIRECT)
    if body.status == "failed":
        query = query.where(Download.status == DownloadStatus.FAILED)
    else:
        query = query.where(Download.status == DownloadStatus.QUEUED)
    if body.source_name:
        query = query.where(Download.source_name == body.source_name)
    if body.error_contains:
        query = query.where(Download.error.contains(body.error_contains))
    ids = list((await session.scalars(query)).all())
    # Review M-07: only rows still in the status that was selected; one that
    # started downloading (or finished) meanwhile is left alone
    expected = [DownloadStatus.FAILED] if body.status == "failed" else [DownloadStatus.QUEUED]
    removed = 0
    for start in range(0, len(ids), 500):
        removed += await _remove_downloads(session, ids[start:start + 500], expected)
    return QueueRemoveOut(removed=removed)


async def _remove_downloads(
    session: AsyncSession, ids: list[int], statuses: list[DownloadStatus] | None = None,
) -> int:
    """Mark downloads as removed and stop their torrents in qBittorrent.

    Direct downloads that are merely queued never start (the queue worker only
    picks up QUEUED items); active torrents are also deleted from qBittorrent
    along with their partial data so 'remove' really stops the transfer.

    Failed torrents are left alone in qBittorrent. A torrent only fails once it
    has finished (an import problem) or has already vanished from the client,
    and the import errors tell the user to import its files manually —
    deleting them on dismiss would destroy exactly what that message points at.

    The REMOVED_BY_USER error text is significant: the monitor's retry logic
    ignores it, so cancelling a queued grab doesn't blacklist that source for
    the chapter the way a real download failure does. Dismissing an
    already-failed row works the same way — the failure is cleared from the
    queue view and the chapter becomes eligible for retry again."""
    statuses = statuses or [*ACTIVE, DownloadStatus.FAILED]
    result = await session.execute(
        select(Download).where(
            Download.id.in_(ids),
            Download.status.in_(statuses),
        )
    )
    downloads = result.scalars().all()
    if not downloads:
        return 0
    hashes = [
        dl.torrent_hash for dl in downloads
        if dl.kind == DownloadKind.TORRENT and dl.torrent_hash
        and dl.status in ACTIVE
    ]
    # Do not hide work until the download client confirms cancellation.
    if hashes:
        values = await registry.apply_settings(session)
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(409, "Enable qBittorrent to stop these torrents before removing them")
        client = QbtClient(
            values["qbittorrent_url"], values["qbittorrent_username"],
            values["qbittorrent_password"],
        )
        try:
            await client.delete_torrents(hashes)
        except Exception as exc:
            raise HTTPException(502, "Could not stop torrents in qBittorrent; items remain visible. Retry removal.") from exc
        finally:
            await client.close()
    # The worker can complete while removal waits for the database or the
    # download client. A stale selection must not cancel completed work.
    removed = await session.execute(
        update(Download)
        .where(Download.id.in_([dl.id for dl in downloads]),
               Download.status.in_(statuses))
        .values(status=DownloadStatus.FAILED, error=REMOVED_BY_USER)
        .execution_options(synchronize_session="evaluate")
    )
    await session.commit()
    return removed.rowcount


@router.delete("/queue/{download_id}", status_code=204)
async def remove_from_queue(download_id: int, session: AsyncSession = Depends(get_session)):
    removed = await _remove_downloads(session, [download_id])
    if removed == 0:
        raise HTTPException(404, "Download not found")


@router.post("/queue/remove", response_model=QueueRemoveOut)
async def remove_many_from_queue(
    body: QueueRemoveIn, session: AsyncSession = Depends(get_session)
):
    """Bulk removal for the queue's multi-select — one call stops and removes
    every selected download."""
    if not body.ids:
        raise HTTPException(422, "No download ids given")
    return QueueRemoveOut(removed=await _remove_downloads(session, body.ids))


class AlternativeIn(BaseModel):
    ids: list[int]


class AlternativeResult(BaseModel):
    id: int
    failed_source: str
    queued_from: str | None = None
    queued_from_label: str = ""


class AlternativeOut(BaseModel):
    queued: int
    results: list[AlternativeResult]


async def _try_alternatives(session: AsyncSession, ids: list[int]) -> AlternativeOut:
    """Fork: queue each failed direct download's chapter from the next linked
    source that has it. The failed row stays (it keeps blocking its source)
    but drops out of the queue once the new download exists."""
    cache: dict = {}
    out = AlternativeOut(queued=0, results=[])
    for download_id in dict.fromkeys(ids):
        dl = await session.get(Download, download_id)
        if dl is None or dl.kind != DownloadKind.DIRECT or dl.status != DownloadStatus.FAILED \
                or dl.error == REMOVED_BY_USER:
            continue
        failed_source = dl.source_name
        source = await queue_source_fallback(session, download_id, cache)
        out.results.append(AlternativeResult(
            id=download_id, failed_source=failed_source, queued_from=source,
            queued_from_label=registry.display_name(source) if source else "",
        ))
        if source:
            out.queued += 1
    return out


@router.post("/queue/{download_id}/alternative", response_model=AlternativeResult)
async def try_alternative_source(download_id: int, session: AsyncSession = Depends(get_session)):
    """Fork: "Try another source" for one failed item."""
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status != DownloadStatus.FAILED or dl.kind != DownloadKind.DIRECT:
        raise HTTPException(409, "Only failed direct downloads can move to another source")
    if dl.chapter_id is None:
        raise HTTPException(409, "This download has no chapter")
    out = await _try_alternatives(session, [download_id])
    result = out.results[0] if out.results else None
    if result is None or not result.queued_from:
        raise HTTPException(409, "No other linked source has this chapter right now")
    return result


@router.post("/queue/alternative", response_model=AlternativeOut)
async def try_alternative_sources(body: AlternativeIn, session: AsyncSession = Depends(get_session)):
    """Fork: "Try another source" for every selected failed item."""
    if not body.ids:
        raise HTTPException(422, "No download ids given")
    if len(body.ids) > 2000:
        raise HTTPException(422, "Select at most 2000 items at a time")
    return await _try_alternatives(session, body.ids)


async def _verify_direct_availability(source_name: str, external_id: str, number: float) -> None:
    source = registry.DIRECT_SOURCES.get(source_name)
    if getattr(source, "requires_chapter_verification", False):
        chapter = (external_id, number)
        if chapter not in await source.verify_chapters([chapter]):
            raise HTTPException(409, f"{source_name} could not verify that this chapter is available")


async def _queue_series(session: AsyncSession, series_id: int | None) -> Series | None:
    if series_id is None:
        return None
    series = await session.scalar(
        select(Series).where(Series.id == series_id, Series.deletion_pending.is_(False))
    )
    if series is None:
        raise HTTPException(404, "Series not found")
    return series


@router.post("/queue/{download_id}/retry", response_model=QueueItemOut)
async def retry_failed_download(
    download_id: int, session: AsyncSession = Depends(get_session)
):
    """Retry a failed Activity item using its original source payload."""
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status != DownloadStatus.FAILED:
        raise HTTPException(409, "Only failed downloads can be retried")
    series = await _queue_series(session, dl.series_id)
    chapter = None
    if dl.chapter_id is not None:
        chapter = await session.get(Chapter, dl.chapter_id)
        if chapter is None or chapter.excluded:
            raise HTTPException(409, "Excluded chapters cannot be retried")

    if dl.kind == DownloadKind.TORRENT:
        values = await registry.apply_settings(session)
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(400, "qBittorrent is not enabled in settings")
        try:
            existing = None
            if dl.torrent_hash:
                # Import failures leave completed data seeding. Track that
                # torrent again without re-fetching an expired signed URL.
                client = QbtClient(values["qbittorrent_url"], values["qbittorrent_username"], values["qbittorrent_password"])
                try:
                    existing = await client.get_torrent(dl.torrent_hash)
                finally:
                    await client.close()
            await _queue_series(session, dl.series_id)
            if existing is None:
                dl.torrent_hash = await submit_torrent(dl.payload, values)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, "Torrent submission failed; check the indexer and qBittorrent settings") from exc
        dl.status = DownloadStatus.DOWNLOADING
    else:
        source = registry.DIRECT_SOURCES.get(dl.source_name)
        if getattr(source, "requires_chapter_verification", False):
            await registry.apply_settings(session)
            if chapter is None:
                raise HTTPException(409, "This download has no chapter to verify")
            await _verify_direct_availability(dl.source_name, dl.payload, chapter.number)
        await _queue_series(session, dl.series_id)
        dl.status = DownloadStatus.QUEUED

    dl.progress = 0.0
    dl.error = ""
    dl.transient_error = False
    session.add(HistoryEvent(
        series_id=dl.series_id,
        chapter_id=dl.chapter_id,
        event="retried",
        source_name=dl.source_name,
        detail=dl.title,
    ))
    await session.commit()

    out = QueueItemOut.model_validate(dl)
    out.series_title = series.title if series else ""
    return out


class RetrySkipped(BaseModel):
    id: int
    reason: str


class RetryOut(BaseModel):
    retried: int
    skipped: list[RetrySkipped]


# Fork: a source that rejected a chapter for having another chapter's pages
# sends the same pages again; while "Reject duplicate chapters" is on, bulk
# Retry leaves those to "Try another source". With it off, the same pages are
# kept, so they are retried like any other failure.
DUPLICATE_ERROR_PREFIX = "duplicate pages rejected:"


@router.post("/queue/retry", response_model=RetryOut)
async def retry_failed_downloads(body: AlternativeIn, session: AsyncSession = Depends(get_session)):
    """Fork: Retry for every selected failed item, each from its own source.
    Items that can't be retried are skipped with the reason."""
    if not body.ids:
        raise HTTPException(422, "No download ids given")
    if len(body.ids) > 2000:
        raise HTTPException(422, "Select at most 2000 items at a time")
    from ..automation import split_names

    out = RetryOut(retried=0, skipped=[])
    skip_duplicates = (
        await settings_service.get(session, "reject_duplicate_chapters")
    ) != "false"
    blocked_by_series: dict[int, set[str]] = {}
    for download_id in dict.fromkeys(body.ids):
        dl = await session.get(Download, download_id)
        # Review M-32: bulk Retry respects a source blocked for the series
        # (by hand or automatically). Retrying one item stays an explicit
        # override, as before.
        if dl is not None and dl.series_id is not None:
            if dl.series_id not in blocked_by_series:
                series = await session.get(Series, dl.series_id)
                blocked_by_series[dl.series_id] = set(
                    split_names(series.blocked_sources) if series else []
                )
            if dl.source_name in blocked_by_series[dl.series_id]:
                out.skipped.append(RetrySkipped(
                    id=download_id,
                    reason="the source is blocked for this series; use Try another source",
                ))
                continue
        if skip_duplicates and dl is not None and dl.status == DownloadStatus.FAILED \
                and (dl.error or "").startswith(DUPLICATE_ERROR_PREFIX):
            out.skipped.append(RetrySkipped(
                id=download_id,
                reason="the source sent another chapter's pages; use Try another source",
            ))
            continue
        try:
            await retry_failed_download(download_id, session)
        except HTTPException as exc:
            await session.rollback()
            out.skipped.append(RetrySkipped(id=download_id, reason=str(exc.detail)))
            continue
        out.retried += 1
    return out


@router.post("/queue/grab", response_model=QueueItemOut, status_code=201)
async def grab(body: GrabIn, session: AsyncSession = Depends(get_session)):
    values = await registry.apply_settings(session)

    if body.chapter_id is not None and body.source_name and body.external_id:
        chapter = await session.get(Chapter, body.chapter_id)
        if chapter is None or chapter.excluded:
            raise HTTPException(404, "Chapter not found")
        series = await _queue_series(session, chapter.series_id)
        # fork (catalog): a catalog-controlled series only takes a release
        # confirmed for this chapter, and the source is asked about its own number
        from .. import catalog_bridge

        source_number = chapter.number
        if catalog_bridge.controlled(series):
            held = await catalog_bridge.install_problem(series, chapter, body.source_name, body.external_id)
            if held:
                raise HTTPException(409, held)
            plan = await catalog_bridge.load_plan(series)
            usable = plan.release.get((body.source_name, str(body.external_id))) if plan else None
            if usable is not None and usable.parsed_number is not None:
                source_number = usable.parsed_number
        await _verify_direct_availability(body.source_name, body.external_id, source_number)
        series = await _queue_series(session, chapter.series_id)
        dl = await enqueue_direct(
            session, series, chapter, body.source_name, body.external_id, group=body.group
        )
    elif body.magnet:
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(400, "qBittorrent is not enabled in settings")
        if not magnet_btih_hex(body.magnet) and not body.magnet.startswith(("http://", "https://")):
            raise HTTPException(422, "Provide a valid btih magnet or an HTTP(S) torrent URL")
        series = await _queue_series(session, body.series_id)
        try:
            dl = await enqueue_torrent(
                session, series, body.magnet, body.title or "manual torrent", values,
                source_name=body.source_name or "manual"
            )
        except DownloadCancelled as exc:
            raise HTTPException(404, "Series not found") from exc
        except Exception as exc:
            raise HTTPException(502, "Torrent submission failed; check the indexer and qBittorrent settings") from exc
    else:
        raise HTTPException(422, "Provide chapter_id+source_name+external_id or magnet")

    out = QueueItemOut.model_validate(dl)
    out.series_title = series.title if series else ""
    return out


@router.get("/history", response_model=list[HistoryOut])
async def get_history(limit: int = 100, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(HistoryEvent, Series.title)
        .outerjoin(Series, HistoryEvent.series_id == Series.id)
        .order_by(HistoryEvent.id.desc())
        .limit(limit)
    )
    items = []
    for ev, series_title in result.all():
        out = HistoryOut.model_validate(ev)
        out.series_title = series_title or ""
        items.append(out)
    return items


# ---- Fork: pause/resume -------------------------------------------------
# Stored as a plain settings row rather than in settings_service.DEFAULTS so
# saving the Settings page (which posts every default key) can never undo a
# pause or resume made from the Activity page.

async def set_queue_paused(session: AsyncSession, paused: bool) -> None:
    row = await session.get(Setting, "queue_paused")
    value = "true" if paused else "false"
    if row is None:
        session.add(Setting(key="queue_paused", value=value))
    else:
        row.value = value
    await session.commit()


async def _queue_state(session: AsyncSession) -> QueueStateOut:
    return QueueStateOut(
        paused=await queue_paused(session),
        active_direct=active_direct_count(),
        parallel_limit=await _direct_parallel_limit(session),
    )


@router.get("/queue/state", response_model=QueueStateOut)
async def get_queue_state(session: AsyncSession = Depends(get_session)):
    return await _queue_state(session)


@router.post("/queue/pause", response_model=QueueStateOut)
async def pause_queue(session: AsyncSession = Depends(get_session)):
    """New direct downloads stop starting; running ones finish."""
    await set_queue_paused(session, True)
    log.info("queue paused")
    return await _queue_state(session)


@router.post("/queue/resume", response_model=QueueStateOut)
async def resume_queue(session: AsyncSession = Depends(get_session)):
    await set_queue_paused(session, False)
    log.info("queue resumed")
    return await _queue_state(session)
