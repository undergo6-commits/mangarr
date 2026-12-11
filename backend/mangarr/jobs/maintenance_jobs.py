"""Fork: scheduled database maintenance and the async cleanup helpers the
System → Database page uses."""

from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import delete, select

from .. import maintenance, settings_service
from ..db import session_scope
from ..models import (
    Chapter,
    Download,
    DownloadStatus,
    HistoryEvent,
    KavitaSync,
    LibraryIssue,
    Series,
    SeriesFolder,
    SeriesSourceLink,
)
from . import tasks

log = logging.getLogger(__name__)

# history kept at least this long when cleanup is on: the calendar and
# activity history read recent events
MIN_RETENTION_DAYS = 30

# Review M-12: one maintenance operation at a time, whether started from
# System → Database or by the hourly job (backup vs. compact vs. restore)
busy = asyncio.Lock()


async def cleanup(retention_days: int) -> dict[str, int]:
    """Delete history, finished downloads and failed downloads older than
    `retention_days` (0 = keep them) plus rows left behind by series that no
    longer exist.

    Review M-04: failures drive source cooldowns, but none of them looks
    back further than FAILED_GRAB_RETRY_AFTER (7 days), and the statistics
    look back 30 days, so with the 30-day minimum below an old failure (or a
    user-removed item, which is stored as a failure) no longer means
    anything."""
    removed: dict[str, int] = {}
    async with session_scope() as session:
        series_ids = select(Series.id)
        if retention_days > 0:
            days = max(MIN_RETENTION_DAYS, retention_days)
            before = maintenance.cutoff(days)
            removed["history"] = (await session.execute(
                delete(HistoryEvent).where(HistoryEvent.created_at < before)
            )).rowcount
            removed["finished_downloads"] = (await session.execute(
                delete(Download).where(
                    Download.status == DownloadStatus.DONE, Download.updated_at < before,
                )
            )).rowcount
            removed["old_failures"] = (await session.execute(
                delete(Download).where(
                    Download.status == DownloadStatus.FAILED, Download.updated_at < before,
                )
            )).rowcount
        removed["orphaned_history"] = (await session.execute(
            delete(HistoryEvent).where(
                HistoryEvent.series_id.is_not(None), HistoryEvent.series_id.not_in(series_ids),
            )
        )).rowcount
        removed["orphaned_downloads"] = (await session.execute(
            delete(Download).where(
                Download.series_id.is_not(None), Download.series_id.not_in(series_ids),
                Download.status.in_([DownloadStatus.DONE, DownloadStatus.FAILED]),
            )
        )).rowcount
        removed["orphaned_issues"] = (await session.execute(
            delete(LibraryIssue).where(LibraryIssue.series_id.not_in(series_ids))
        )).rowcount
        removed["orphaned_chapters"] = (await session.execute(
            delete(Chapter).where(
                Chapter.series_id.not_in(series_ids),
                Chapter.id.not_in(
                    select(Download.chapter_id).where(Download.chapter_id.is_not(None))
                ),
                Chapter.id.not_in(
                    select(HistoryEvent.chapter_id).where(HistoryEvent.chapter_id.is_not(None))
                ),
            )
        )).rowcount
        removed["orphaned_source_links"] = (await session.execute(
            delete(SeriesSourceLink).where(SeriesSourceLink.series_id.not_in(series_ids))
        )).rowcount
        removed["orphaned_folders"] = (await session.execute(
            delete(SeriesFolder).where(SeriesFolder.series_id.not_in(series_ids))
        )).rowcount
        # Fork: Kavita scan rows of deleted series (their files were kept,
        # so there is nothing left for Kavita to be told)
        removed["orphaned_kavita_scans"] = (await session.execute(
            delete(KavitaSync).where(KavitaSync.series_id.not_in(series_ids))
        )).rowcount
        await session.commit()
    total = sum(removed.values())
    if total:
        log.info("database cleanup removed %d row(s): %s", total, removed)
    return removed


async def wait_for_idle_queue(timeout: float = 600) -> bool:
    """Wait until no direct download is running (the caller has paused the
    queue so none start). Returns False on timeout."""
    deadline = time.monotonic() + timeout
    while tasks.active_direct_count():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(2)
    return True


async def run_scheduled_maintenance() -> None:
    """Hourly: write a scheduled backup when one is due, prune old ones, and
    apply history retention."""
    async with session_scope() as session:
        values = await settings_service.get_all(session)
    async with busy:
        await _scheduled_maintenance(values)


async def _scheduled_maintenance(values: dict[str, str]) -> None:
    try:
        if values.get("backup_enabled") == "true":
            hours = max(1, int(values.get("backup_interval_hours") or 24))
            latest = await asyncio.to_thread(maintenance.latest_scheduled)
            due = latest is None or (
                maintenance.cutoff(0) - latest.created_at
            ).total_seconds() >= hours * 3600 - 300
            if due:
                await asyncio.to_thread(maintenance.create_backup, "scheduled")
                await asyncio.to_thread(
                    maintenance.prune_scheduled, int(values.get("backup_retention") or 7),
                )
    except Exception:
        log.exception("scheduled backup failed")
    try:
        await cleanup(int(values.get("history_retention_days") or 0))
    except Exception:
        log.exception("scheduled database cleanup failed")
    # Fork (performance): drop saved file fingerprints and chapter lists
    # nothing has used for a while
    try:
        await asyncio.to_thread(_prune_saved_caches)
    except Exception:
        log.exception("pruning saved caches failed")


def _prune_saved_caches() -> None:
    from ..library import matcher
    from ..sources import saved_metadata

    signatures = matcher.saved_signatures.prune()
    lists = saved_metadata.saved_metadata.prune()
    if signatures or lists:
        log.info("Pruned %d unused saved file fingerprints and %d old chapter lists", signatures, lists)
