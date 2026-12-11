"""Fork: System → Status — health checks and disk space."""

from __future__ import annotations

import logging

import asyncio
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import kavita, logbuffer, maintenance, settings_service
from .config import config
from .download.qbittorrent import test_connection as qbt_test
from .jobs import tasks
from .library.scanner import root_unavailable
from .sources import registry
from .sources.suwayomi import SERVER_FAILURE_MARKERS
from .models import Chapter, Download, DownloadKind, DownloadStatus, RootFolder, Series
from .workers import PROBES, run_in

# a path that does not answer within this long is reported as unavailable
# (a dead SMB mount can block a stat for minutes)
PATH_TIMEOUT = 10.0
LOW_SPACE_FRACTION = 0.10
# warn below 10% free, or below this much free on any disk however big
LOW_SPACE_BYTES = 5 * 1024**3
CRITICAL_SPACE_FRACTION = 0.03
FAILURES_WARN = 10
# integration probes are cached so the status page can poll cheaply
PROBE_TTL = 300.0
_probe_cache: dict[str, tuple[float, str]] = {}
STARTED = datetime.now(timezone.utc)


@dataclass
class Check:
    level: str  # "error" | "warning" | "info"
    source: str
    message: str
    help: str = ""


@dataclass
class DiskInfo:
    path: str
    label: str
    total: int
    free: int
    available: bool
    error: str = ""


# Review M-06: a timed-out probe's thread stays blocked on the hung mount, so
# never start a second probe of the same thing while one is still running,
# and after a timeout report the path as not responding for a while instead
# of probing it again on every page load. Only 4 probe threads exist.
STALL_COOLDOWN = 300.0
_outstanding: dict[tuple, asyncio.Future] = {}
_stalled_until: dict[tuple, float] = {}


def _probe_finished(key: tuple, future: asyncio.Future) -> None:
    if _outstanding.get(key) is future:
        del _outstanding[key]
    if future.cancelled():
        return
    if future.exception() is None:
        # it answered after all: the mount is back
        _stalled_until.pop(key, None)


async def _with_timeout(fn, *args):
    # own pool: a stalled mount ties up probe threads, never file work
    key = (getattr(fn, "__qualname__", repr(fn)), *args)
    if time.monotonic() < _stalled_until.get(key, 0.0):
        raise asyncio.TimeoutError
    future = _outstanding.get(key)
    if future is None:
        future = asyncio.ensure_future(run_in(PROBES, fn, *args))
        _outstanding[key] = future
        future.add_done_callback(lambda done, key=key: _probe_finished(key, done))
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=PATH_TIMEOUT)
    except asyncio.TimeoutError:
        _stalled_until[key] = time.monotonic() + STALL_COOLDOWN
        raise


async def disk_space(session: AsyncSession) -> list[DiskInfo]:
    roots = (await session.scalars(select(RootFolder).order_by(RootFolder.path))).all()
    targets = [(root.path, "Root folder") for root in roots]
    targets.append((str(config.data_dir), "Mangarr data (database, backups)"))
    out = []
    for path, label in targets:
        try:
            usage = await _with_timeout(shutil.disk_usage, path)
            out.append(DiskInfo(path, label, usage.total, usage.free, True))
        except asyncio.TimeoutError:
            out.append(DiskInfo(path, label, 0, 0, False, "not responding (stalled mount?)"))
        except OSError as exc:
            out.append(DiskInfo(path, label, 0, 0, False, str(exc)))
    return out


async def _probe(key: str, coro_factory) -> str:
    """Cached integration check: '' when fine, else the error text."""
    cached = _probe_cache.get(key)
    if cached and time.monotonic() - cached[0] < PROBE_TTL:
        return cached[1]
    try:
        await asyncio.wait_for(coro_factory(), timeout=20)
        result = ""
    except asyncio.TimeoutError:
        result = "did not respond within 20 seconds"
    except Exception as exc:  # noqa: BLE001 — any failure is the finding
        result = str(exc) or type(exc).__name__
    _probe_cache[key] = (time.monotonic(), result)
    return result


def clear_probe_cache() -> None:
    _probe_cache.clear()


# one result is shared for this long, however many browser tabs poll it
CHECKS_TTL = 30.0
_checks_cache: tuple[float, list] | None = None
_checks_lock = asyncio.Lock()


async def run_checks(session: AsyncSession, fresh: bool = False) -> list[Check]:
    global _checks_cache
    async with _checks_lock:
        if not fresh and _checks_cache and time.monotonic() - _checks_cache[0] < CHECKS_TTL:
            return _checks_cache[1]
        checks = await _run_checks(session)
        _checks_cache = (time.monotonic(), checks)
        return checks


async def _run_checks(session: AsyncSession) -> list[Check]:
    checks: list[Check] = []
    values = await settings_service.get_all(session)
    now = datetime.now(timezone.utc)

    # root folders reachable
    roots = (await session.scalars(select(RootFolder).order_by(RootFolder.path))).all()
    with_files = set((await session.scalars(
        select(Series.root_folder_id)
        .join(Chapter, Chapter.series_id == Series.id)
        .where(Chapter.downloaded.is_(True))
        .distinct()
    )).all())
    for root in roots:
        try:
            reason = await _with_timeout(root_unavailable, Path(root.path), root.id in with_files)
        except asyncio.TimeoutError:
            reason = f"library root folder {root.path} is not responding — stalled mount?"
        if reason:
            checks.append(Check(
                "error", "Root folder", reason,
                "Downloads and scans for series in this folder are paused until it is back. "
                "Check the SMB mount on the Mangarr host (mount | grep cifs).",
            ))

    # disk space
    for disk in await disk_space(session):
        if not disk.available:
            if disk.label != "Root folder":
                checks.append(Check("error", "Disk space", f"{disk.path}: {disk.error}"))
            continue
        fraction = disk.free / disk.total if disk.total else 1.0
        if fraction < CRITICAL_SPACE_FRACTION:
            level = "error"
        elif fraction < LOW_SPACE_FRACTION or disk.free < LOW_SPACE_BYTES:
            level = "warning"
        else:
            continue
        checks.append(Check(
            level, "Disk space",
            f"{disk.path} has {disk.free / 1024**3:.1f} GiB free ({fraction:.0%})",
        ))

    # queue
    if await tasks.queue_paused(session):
        checks.append(Check("info", "Queue", "The download queue is paused.",
                            "Resume it on the Activity page."))

    # sources skipping after transient failures
    for name, retry_at in sorted(tasks._source_retry_at.items()):
        remaining = retry_at - time.monotonic()
        if remaining > 0:
            checks.append(Check(
                "warning", "Source",
                f"{registry.display_name(name)} is failing and is skipped for another {max(1, round(remaining / 60))} min",
                "Usually the site is down or rate-limiting. It is retried automatically.",
            ))

    # sources with many failures and no successes in the last day
    day_ago = now - timedelta(hours=24)
    rows = (await session.execute(
        select(Download.source_name, Download.status, func.count(Download.id))
        .where(Download.kind == DownloadKind.DIRECT, Download.updated_at >= day_ago,
               Download.status.in_([DownloadStatus.DONE, DownloadStatus.FAILED]),
               Download.error != tasks.REMOVED_BY_USER,
               # Fork: a broken Suwayomi server is not the site's fault
               *[~func.lower(Download.error).contains(m) for m in SERVER_FAILURE_MARKERS])
        .group_by(Download.source_name, Download.status)
    )).all()
    by_source: dict[str, dict[DownloadStatus, int]] = {}
    for source, status, count in rows:
        by_source.setdefault(source, {})[status] = count
    for source, counts in sorted(by_source.items()):
        failed = counts.get(DownloadStatus.FAILED, 0)
        done = counts.get(DownloadStatus.DONE, 0)
        if failed >= FAILURES_WARN and failed > done:
            checks.append(Check(
                "warning", "Source",
                f"{registry.display_name(source)}: {failed} failed and {done} successful "
                "downloads in the last 24 hours",
                "The site may have changed or be blocking requests. See System → Blocklist.",
            ))

    # integrations
    if kavita.is_configured(values):
        error = await _probe("kavita", lambda: kavita.test_connection(
            values["kavita_url"], values["kavita_api_key"]))
        if error:
            checks.append(Check("warning", "Kavita", f"Kavita is unreachable: {error}",
                                "New chapters still download; Kavita just isn't told to scan."))
    if values.get("suwayomi_enabled") == "true" and values.get("suwayomi_url"):
        from .sources.suwayomi import SuwayomiClient

        error = await _probe("suwayomi", lambda: SuwayomiClient(values["suwayomi_url"], timeout=15).about())
        if error:
            checks.append(Check(
                "error", "Suwayomi", f"Suwayomi is unreachable: {error}",
                "Suwayomi sources can't search or download until it is back. "
                "On manga-mgr: sudo docker ps; sudo docker logs suwayomi",
            ))
    if values.get("qbittorrent_enabled") == "true":
        async def qbt():
            await qbt_test(values["qbittorrent_url"], values["qbittorrent_username"],
                           values["qbittorrent_password"])
        error = await _probe("qbittorrent", qbt)
        if error:
            checks.append(Check("warning", "qBittorrent", f"qBittorrent is unreachable: {error}"))

    # database
    locked = logbuffer.count_since(day_ago, "database is locked")
    if locked:
        checks.append(Check(
            "warning", "Database",
            f'"database is locked" happened {locked} time(s) in the last 24 hours',
            "Something held the database too long. Check System → Logs around those times.",
        ))
    if values.get("backup_enabled") == "true":
        hours = max(1, int(values.get("backup_interval_hours") or 24))
        # Review M-06: the backup folder is local; keep it out of the probe
        # pool that hung network mounts can fill, and never wait unbounded
        stalled = False
        try:
            latest = await asyncio.wait_for(
                asyncio.to_thread(maintenance.latest_scheduled), timeout=PATH_TIMEOUT,
            )
        except asyncio.TimeoutError:
            latest, stalled = None, True
            checks.append(Check("warning", "Database", "The backup folder is not responding."))
        overdue = timedelta(hours=hours * 2 + 1)
        if stalled:
            pass
        elif latest is None:
            if now - STARTED > overdue:
                checks.append(Check("warning", "Database", "No scheduled backup has been made yet."))
        elif now - latest.created_at > overdue:
            checks.append(Check(
                "warning", "Database",
                f"The last scheduled backup is from {latest.created_at:%Y-%m-%d %H:%M}",
                "Check System → Logs for 'scheduled backup failed'.",
            ))

    # interrupted / stuck direct downloads
    stuck_before = now - tasks.DIRECT_STALL_TIMEOUT * 2
    stuck = (await session.execute(
        select(func.count(Download.id)).where(
            Download.kind == DownloadKind.DIRECT,
            Download.status == DownloadStatus.DOWNLOADING,
            Download.updated_at < stuck_before,
        )
    )).scalar_one()
    if stuck:
        checks.append(Check("warning", "Queue",
                            f"{stuck} download(s) have shown no progress for over 30 minutes"))

    # Fork: series probably matched to the wrong metadata entry
    try:
        from . import match_check

        suspects = await match_check.find_suspects(session)
        if suspects:
            checks.append(Check(
                "warning", "Library",
                f"{len(suspects)} series may be matched to the wrong manga "
                f"(for example {suspects[0].title!r}).",
                "Review them under System → Needs Attention: use Fix Match, or confirm the match "
                "if it is right.",
            ))
    except Exception:
        logging.getLogger(__name__).exception("match check failed")

    # Fork: sources paused because they refused many requests in a row
    for name, (status, count) in tasks.refusing_sources().items():
        checks.append(Check(
            "warning", "Sources",
            f"{registry.display_name(name)} refused its last {count} requests (HTTP {status}) "
            f"and is paused for up to {int(tasks.REFUSAL_COOLDOWN_SECONDS // 60)} minutes.",
            "The site is probably blocking this server. Turn the source off in Settings → "
            "Sources; other linked sources keep covering its series. Search the log for "
            "\"refused its last\".",
        ))

    # Fork: sources that keep timing out during refreshes
    from . import source_health

    try:
        values = await registry.apply_settings(session)
        enabled = {src.name for src in registry.enabled_direct_sources(values)}
        for tip in source_health.suggestions(await source_health.load(session), enabled):
            label = registry.display_name(tip.source_name)
            if tip.consecutive >= source_health.STREAK:
                what = f"has not answered its last {tip.consecutive} requests in time"
            else:
                what = f"did not answer {tip.timeouts} of its {tip.calls} requests in time this week"
            where = f" (most recently for {tip.last_series})" if tip.last_series else ""
            checks.append(Check(
                "warning", "Sources", f"{label} {what}{where}.",
                "Refreshes skip it after 90 seconds each time. If it keeps happening, disable it "
                "in Settings → Sources or move it below a faster source, or replace it with "
                "another site that has the same series. Search the log for \"no answer within\".",
            ))
    except Exception:
        logging.getLogger(__name__).exception("source timeout check failed")

    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(checks, key=lambda c: order[c.level])


def library_size(paths: list[str]) -> dict[str, tuple[int, int]]:
    """Total bytes and CBZ/archive count under each path (slow over SMB)."""
    out = {}
    for root in paths:
        total = files = 0
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                                files += 1
                        except OSError:
                            continue
            except OSError:
                continue
        out[root] = (total, files)
    return out
