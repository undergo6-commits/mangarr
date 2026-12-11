import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ..db import session_scope
from .. import settings_service
from ..import_lists import sync_all_lists
from .tasks import monitor_all, process_direct_queue, recover_interrupted_downloads, sync_qbittorrent

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

DEFAULT_MONITOR_MINUTES = 60
DEFAULT_IMPORT_LIST_HOURS = 6


async def start() -> None:
    from ..api.series import resume_pending_deletions
    from ..sources import registry

    # Fork: register Suwayomi sources before anything looks a source up
    async with session_scope() as session:
        await registry.apply_settings(session)

    async with session_scope() as session:
        raw = await settings_service.get(session, "monitor_interval_minutes")
        raw_lists = await settings_service.get(session, "import_list_sync_hours")
        qbittorrent_on = await settings_service.get(session, "qbittorrent_enabled") == "true"
    try:
        list_hours = max(1, int(raw_lists))
    except (TypeError, ValueError):
        log.warning("invalid import_list_sync_hours %r; using %d",
                    raw_lists, DEFAULT_IMPORT_LIST_HOURS)
        list_hours = DEFAULT_IMPORT_LIST_HOURS
    try:
        interval = max(1, int(raw))
    except (TypeError, ValueError):
        # a bad stored value must not prevent startup
        log.warning("invalid monitor_interval_minutes %r; using %d", raw, DEFAULT_MONITOR_MINUTES)
        interval = DEFAULT_MONITOR_MINUTES

    # downloads interrupted by the previous shutdown would otherwise be
    # stranded in a state the queue worker never picks up
    await recover_interrupted_downloads()
    await resume_pending_deletions()
    # Fork: pick up a Catalog bulk action a restart cut short
    try:
        from .. import catalog_bridge

        await catalog_bridge.resume_interrupted_job()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not resume catalog bulk action: %s", exc)

    scheduler.add_job(
        resume_pending_deletions, "interval", minutes=1,
        id="series_deletions", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        process_direct_queue, "interval", seconds=10,
        id="direct_queue", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        sync_qbittorrent, "interval", seconds=8,
        id="qbt_sync", max_instances=1, coalesce=True,
        # Fork (roadmap A-04): paused while qBittorrent is off; turning it on
        # in Settings resumes it (set_qbittorrent_sync)
        **({} if qbittorrent_on else {"next_run_time": None}),
    )
    scheduler.add_job(
        monitor_all, "interval", minutes=interval,
        id="monitor", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        sync_all_lists, "interval", hours=list_hours,
        id="import_lists", max_instances=1, coalesce=True,
    )
    # Fork: backups due / history retention, checked hourly
    from .maintenance_jobs import run_scheduled_maintenance
    scheduler.add_job(
        run_scheduled_maintenance, "interval", hours=1,
        id="maintenance", max_instances=1, coalesce=True,
        next_run_time=datetime.now() + timedelta(minutes=5),
    )
    # Fork: Suwayomi extension update check (banner)
    from ..api.suwayomi import check_updates
    scheduler.add_job(
        check_updates, "interval", hours=6,
        id="suwayomi_updates", max_instances=1, coalesce=True,
        next_run_time=datetime.now() + timedelta(minutes=2),
    )
    # Fork: save which sources timed out during refreshes (source_health)
    from ..source_health import flush as flush_source_health
    scheduler.add_job(
        flush_source_health, "interval", minutes=5,
        id="source_health", max_instances=1, coalesce=True,
    )
    # Fork: queued Kavita scans (kavita_sync)
    from ..kavita_sync import process_queue as process_kavita_queue
    scheduler.add_job(
        process_kavita_queue, "interval", seconds=15,
        id="kavita_scans", max_instances=1, coalesce=True,
    )
    # Fork: automatic identity check (MangaBaka + Kavita), a batch at a time
    from ..catalog_identity import check_pending as check_identities
    scheduler.add_job(
        check_identities, "interval", hours=6, id="identity_check",
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=10),
        max_instances=1, coalesce=True,
    )
    # Fork: System → Tasks
    from . import tracking
    from .tasks import scan_all_series, scan_all_metadata_issues
    scheduler.add_listener(tracking.on_event, tracking.EVENT_MASK)
    tracking.register_manual("library_scan", scan_all_series)
    tracking.register_manual("issue_scan", scan_all_metadata_issues)
    from .chapter_cleanup import scan as chapter_cleanup_scan
    tracking.register_manual("chapter_cleanup", chapter_cleanup_scan)
    from .chapter_repair import scan as chapter_repair_scan
    tracking.register_manual("chapter_repair", chapter_repair_scan)
    from .library_rename import scan as library_rename_scan
    tracking.register_manual("library_rename", library_rename_scan)
    tracking.register_manual("identity_check", check_identities)
    from .tasks import RECENT_WINDOWS, recent_check
    for task_id in RECENT_WINDOWS:
        tracking.register_manual(task_id, recent_check(task_id))
    # Fork (PERF-06): count each job's web requests under its name, and log
    # a summary of them once an hour (request_stats)
    from .. import request_stats
    scheduler.add_job(
        request_stats.log_and_reset_hour, "interval", hours=1,
        id="request_stats", max_instances=1, coalesce=True,
    )
    for job in scheduler.get_jobs():
        job.modify(func=request_stats.labelled(job.id, job.func))
    scheduler.start()
    log.info("Scheduler started (monitor every %d min)", interval)


def reschedule_monitor(minutes: int) -> None:
    """Apply a new monitor interval without restarting the app."""
    if scheduler.running and scheduler.get_job("monitor"):
        scheduler.reschedule_job("monitor", trigger="interval", minutes=max(1, minutes))
        log.info("Monitor rescheduled to every %d min", minutes)


def reschedule_import_lists(hours: int) -> None:
    if scheduler.running and scheduler.get_job("import_lists"):
        scheduler.reschedule_job("import_lists", trigger="interval", hours=max(1, hours))
        log.info("Import lists rescheduled to every %d h", hours)


def set_qbittorrent_sync(enabled: bool) -> None:
    """Fork (roadmap A-04): run the 8-second qBittorrent sync only while
    qBittorrent is enabled."""
    if scheduler.running and scheduler.get_job("qbt_sync"):
        if enabled:
            scheduler.resume_job("qbt_sync")
        else:
            scheduler.pause_job("qbt_sync")
        log.info("qBittorrent sync %s", "resumed" if enabled else "paused")


def shutdown() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
