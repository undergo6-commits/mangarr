"""Fork: how each source is doing — System → Sources and the series page.

Counts come from the downloads table (direct downloads finished or failed in
the last WINDOW), refresh timeouts from source_health, refusals and pauses
from the in-memory state in jobs.tasks.

Also blocks a source for one series after SERIES_FAILURE_STREAK failures in a
row there (e.g. a Suwayomi source that lists a series' chapters but sends no
pages), without touching any other series.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .automation import split_names
from .models import Download, DownloadKind, DownloadStatus, HistoryEvent, Series

log = logging.getLogger(__name__)

WINDOW = timedelta(days=7)
SERIES_FAILURE_STREAK = 5
AUTO_BLOCK_EVENT = "source_blocked"
# recorded when a source is allowed again for a series (Unblock, or removed
# from the series' Automation block list); failures before it don't count
UNBLOCK_EVENT = "source_unblocked"
MAX_FAILING_SERIES = 50
REMOVED_BY_USER = "removed by user"  # same text as jobs.tasks.REMOVED_BY_USER
LIBRARY_UNAVAILABLE_PREFIX = "library unavailable"
DUPLICATE_PREFIX = "duplicate pages rejected"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


_HTTP = re.compile(r"HTTP(?: error)? (\d{3})|'(\d{3}) [A-Za-z ]+'")


def error_kind(error: str) -> str:
    """A short category for a failure message, so counts group sensibly."""
    text = (error or "").strip()
    low = text.lower()
    if not text:
        return "Unknown error"
    if "returned no pages" in low:
        return "No pages"
    if low.startswith(DUPLICATE_PREFIX):
        return "Placeholder pages" if "placeholder" in low else "Another chapter's pages"
    if low.startswith(LIBRARY_UNAVAILABLE_PREFIX):
        return "Library unavailable"
    if "stalled" in low:
        return "Stalled"
    if "not a supported image" in low:
        return "Page is not an image"
    if "byte limit" in low:
        return "Too large"
    match = _HTTP.search(text)
    if match:
        code = match.group(1) or match.group(2)
        prefix = "Page failed" if low.startswith("page ") else "Source error"
        return f"{prefix}: HTTP {code}"
    if "suwayomi" in low:
        return "Suwayomi error"
    if low.startswith("page "):
        return "Page failed"
    return re.sub(r"\d+(\.\d+)?", "N", text)[:60]


# ------------------------------------------------------------ auto block

def _counts_toward_streak(dl: Download) -> bool:
    """Failures that say the source can't serve this series. Not a network
    blip (retried anyway), a missing library, a removal or duplicate pages."""
    error = (dl.error or "").lower()
    return not (
        dl.transient_error
        or error == REMOVED_BY_USER
        or error.startswith(LIBRARY_UNAVAILABLE_PREFIX)
        or error.startswith(DUPLICATE_PREFIX)
    )


async def _evaluation_start(session: AsyncSession, series_id: int, source_name: str) -> datetime:
    """Review M-27/M-28: only failures in the last WINDOW and after the
    source was last allowed again for this series count toward a block."""
    since = _now() - WINDOW
    unblocked = _aware(await session.scalar(
        select(func.max(HistoryEvent.created_at)).where(
            HistoryEvent.series_id == series_id,
            HistoryEvent.source_name == source_name,
            HistoryEvent.event == UNBLOCK_EVENT,
        )
    ))
    return max(since, unblocked) if unblocked is not None else since


async def maybe_block_for_series(session: AsyncSession, series_id: int, source_name: str) -> bool:
    """Block `source_name` for this series after SERIES_FAILURE_STREAK failed
    downloads in a row (different chapters, nothing finished in between, all
    within WINDOW and since the source was last unblocked there). Queued
    items from it for this series are dropped so other sources get them.
    True when it blocked. Commits."""
    since = await _evaluation_start(session, series_id, source_name)
    rows = list((await session.scalars(
        select(Download)
        .where(
            Download.series_id == series_id,
            Download.source_name == source_name,
            Download.kind == DownloadKind.DIRECT,
            Download.status.in_([DownloadStatus.DONE, DownloadStatus.FAILED]),
            Download.error != REMOVED_BY_USER,
            Download.updated_at > since,
        )
        .order_by(Download.updated_at.desc(), Download.id.desc())
        .limit(SERIES_FAILURE_STREAK)
    )).all())
    if len(rows) < SERIES_FAILURE_STREAK:
        return False
    if any(dl.status != DownloadStatus.FAILED or not _counts_toward_streak(dl) for dl in rows):
        return False
    if len({dl.chapter_id for dl in rows}) < SERIES_FAILURE_STREAK:
        return False  # the same chapter retried is not a pattern
    series = await session.get(Series, series_id)
    if series is None:
        return False
    blocked = split_names(series.blocked_sources)
    if source_name in blocked:
        return False
    series.blocked_sources = ",".join([*blocked, source_name])
    await session.execute(
        update(Download)
        .where(
            Download.series_id == series_id,
            Download.source_name == source_name,
            Download.status == DownloadStatus.QUEUED,
        )
        .values(status=DownloadStatus.FAILED, error=REMOVED_BY_USER)
        .execution_options(synchronize_session=False)
    )
    kind = error_kind(rows[0].error)
    detail = (f"blocked for this series after {SERIES_FAILURE_STREAK} failed downloads "
              f"in a row ({kind})")
    session.add(HistoryEvent(series_id=series_id, event=AUTO_BLOCK_EVENT,
                             source_name=source_name, detail=detail))
    await session.commit()
    from .sources import registry

    log.warning("source %s %s: %r. Other series still use it; unblock it under the "
                "series' Automation button", registry.display_name(source_name), detail,
                series.title)
    return True


def note_unblocked(session: AsyncSession, series_id: int, names, detail: str) -> None:
    """Record that these sources are allowed again for the series (caller
    commits): their earlier failures stop counting toward a new block, and
    an earlier automatic block is no longer reported."""
    for name in names:
        session.add(HistoryEvent(series_id=series_id, event=UNBLOCK_EVENT,
                                 source_name=name, detail=detail))


async def auto_blocked(session: AsyncSession, series_id: int | None = None) -> dict[tuple[int, str], datetime]:
    """(series_id, source) → when it was blocked automatically, for pairs
    whose latest block/unblock event is an automatic block (review M-29: a
    later unblock, or a manual block after one, is not reported as automatic)."""
    query = select(
        HistoryEvent.series_id, HistoryEvent.source_name, HistoryEvent.created_at,
        HistoryEvent.id, HistoryEvent.event,
    ).where(HistoryEvent.event.in_([AUTO_BLOCK_EVENT, UNBLOCK_EVENT]))
    if series_id is not None:
        query = query.where(HistoryEvent.series_id == series_id)
    latest: dict[tuple[int, str], tuple[datetime, int, str]] = {}
    for sid, name, at, event_id, event in (await session.execute(query)).all():
        if sid is None or not name:
            continue
        at = _aware(at)
        key = (sid, name)
        if key not in latest or (at, event_id) > latest[key][:2]:
            latest[key] = (at, event_id, event)
    return {key: at for key, (at, _, event) in latest.items() if event == AUTO_BLOCK_EVENT}


# ------------------------------------------------------------ report

@dataclass
class SeriesStat:
    series_id: int
    title: str
    ok: int = 0
    failed: int = 0
    last_error: str = ""
    last_failed_at: datetime | None = None
    blocked: bool = False
    auto_blocked_at: datetime | None = None


@dataclass
class SourceStat:
    name: str
    label: str
    suwayomi: bool
    enabled: bool
    ok: int = 0
    failed: int = 0
    errors: list[tuple[str, int]] = field(default_factory=list)
    refresh_calls: int = 0
    refresh_timeouts: int = 0
    refusing: str = ""
    paused: bool = False
    blocked_series: int = 0
    failing_series: list[SeriesStat] = field(default_factory=list)


async def _download_rows(session: AsyncSession, since: datetime, series_id: int | None = None):
    query = select(
        Download.source_name, Download.series_id, Download.status, Download.error,
        Download.updated_at,
    ).where(
        Download.kind == DownloadKind.DIRECT,
        Download.status.in_([DownloadStatus.DONE, DownloadStatus.FAILED]),
        Download.updated_at >= since,
        Download.error != REMOVED_BY_USER,
    )
    if series_id is not None:
        query = query.where(Download.series_id == series_id)
    return (await session.execute(query)).all()


async def system_report(session: AsyncSession, values: dict[str, str]) -> list[SourceStat]:
    from . import source_health
    from .jobs import tasks
    from .sources import registry
    from .sources.suwayomi import PREFIX as SUWA_PREFIX

    since = _now() - WINDOW
    enabled = [src.name for src in registry.enabled_direct_sources(values)]
    stats: dict[str, SourceStat] = {}

    def stat(name: str) -> SourceStat:
        if name not in stats:
            stats[name] = SourceStat(
                name=name, label=registry.display_name(name),
                suwayomi=name.startswith(SUWA_PREFIX), enabled=name in enabled,
            )
        return stats[name]

    for name in enabled:
        stat(name)

    errors: dict[str, Counter] = defaultdict(Counter)
    per_series: dict[str, dict[int, SeriesStat]] = defaultdict(dict)
    for name, series_id, status, error, updated_at in await _download_rows(session, since):
        if not name:
            continue
        entry = stat(name)
        bucket = None
        if series_id is not None:
            bucket = per_series[name].setdefault(series_id, SeriesStat(series_id, ""))
        if status == DownloadStatus.DONE:
            entry.ok += 1
            if bucket:
                bucket.ok += 1
            continue
        entry.failed += 1
        errors[name][error_kind(error)] += 1
        if bucket:
            bucket.failed += 1
            updated_at = _aware(updated_at)
            if bucket.last_failed_at is None or updated_at > bucket.last_failed_at:
                bucket.last_failed_at = updated_at
                bucket.last_error = (error or "")[:300]

    auto = await auto_blocked(session)
    series_rows = (await session.execute(
        select(Series.id, Series.title, Series.blocked_sources)
    )).all()
    titles = {sid: title for sid, title, _ in series_rows}
    blocked_by = {sid: set(split_names(blocked)) for sid, _, blocked in series_rows}
    for name, entry in stats.items():
        entry.errors = errors[name].most_common(3)
        entry.blocked_series = sum(1 for names in blocked_by.values() if name in names)
        failing = []
        for sid, bucket in per_series[name].items():
            if not bucket.failed or sid not in titles:
                continue
            bucket.title = titles[sid]
            bucket.blocked = name in blocked_by.get(sid, set())
            bucket.auto_blocked_at = auto.get((sid, name))
            failing.append(bucket)
        failing.sort(key=lambda b: (b.ok > 0, -b.failed, b.title.lower()))
        entry.failing_series = failing[:MAX_FAILING_SERIES]

    now = _now()
    for row in await source_health.load(session):
        if row.source_name not in stats:
            continue
        started = _aware(row.window_started_at)
        if started is not None and now - started <= source_health.WINDOW:
            stats[row.source_name].refresh_calls = row.calls
            stats[row.source_name].refresh_timeouts = row.timeouts
    for name, (status, _count) in tasks.refusing_sources().items():
        if name in stats:
            stats[name].refusing = f"HTTP {status}"
    for name, entry in stats.items():
        entry.paused = tasks._source_cooling_down(name)

    order = {name: i for i, name in enumerate(enabled)}
    return sorted(stats.values(), key=lambda s: (not s.enabled, order.get(s.name, 10**6), s.label.lower()))


async def series_report(session: AsyncSession, series: Series, values: dict[str, str]) -> list[dict]:
    """Per linked source for one series."""
    from .sources import registry

    since = _now() - WINDOW
    counts: dict[str, dict] = defaultdict(lambda: {"ok": 0, "failed": 0, "last_error": "",
                                                    "last_failed_at": None})
    for name, _sid, status, error, updated_at in await _download_rows(session, since, series.id):
        entry = counts[name]
        if status == DownloadStatus.DONE:
            entry["ok"] += 1
            continue
        entry["failed"] += 1
        updated_at = _aware(updated_at)
        if entry["last_failed_at"] is None or updated_at > entry["last_failed_at"]:
            entry["last_failed_at"] = updated_at
            entry["last_error"] = (error or "")[:300]
    blocked = set(split_names(series.blocked_sources))
    auto = await auto_blocked(session, series.id)
    enabled = {src.name for src in registry.enabled_direct_sources(values)}
    names = [link.source_name for link in series.source_links]
    names += [name for name in counts if name not in names]
    out = []
    for name in names:
        entry = counts[name]
        out.append({
            "name": name,
            "label": registry.display_name(name),
            "enabled": name in enabled,
            "linked": name in {link.source_name for link in series.source_links},
            "ok": entry["ok"],
            "failed": entry["failed"],
            "last_error": entry["last_error"],
            "last_failed_at": entry["last_failed_at"],
            "blocked": name in blocked,
            "auto_blocked_at": auto.get((series.id, name)),
        })
    return out
