"""Fork: which sources keep timing out during refreshes.

Every bounded source call in a refresh (jobs.tasks._bounded) reports whether
it answered in time. Results are buffered in memory and written every few
minutes (flush), so tracking adds no database writes to a refresh. A source
that timed out in most of its recent requests, or several times in a row,
is pointed out on System → Status with a suggestion to disable or replace it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .db import session_scope
from .models import SourceHealth, SourcePause

log = logging.getLogger(__name__)

WINDOW = timedelta(days=7)
MIN_CALLS = 5          # don't judge a source on fewer requests than this
TIMEOUT_SHARE = 0.8    # ... and warn when at least this share timed out
STREAK = 5             # or when this many requests in a row timed out
MAX_PENDING = 10_000   # buffered results kept per source (newest win)


@dataclass
class _Event:
    at: datetime
    timed_out: bool
    series: str


_pending: dict[str, list[_Event]] = {}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def record(source_name: str, timed_out: bool, series_title: str = "") -> None:
    """Note one request that answered in time (with data or an error) or
    timed out. Never touches the database."""
    events = _pending.setdefault(source_name, [])
    events.append(_Event(utcnow(), timed_out, series_title))
    # review M-23: a stuck flush must not grow this without bound; the newest
    # results are the ones worth keeping
    del events[:-MAX_PENDING]


# Fork (System → Performance): pauses waiting to be written, and how long
# they're kept
_pauses: list[SourcePause] = []
PAUSE_RETENTION = timedelta(days=90)


def record_pause(source_name: str, minutes: float, reason: str) -> None:
    """Note that a source was paused (no database access here)."""
    _pauses.append(SourcePause(source_name=source_name, started_at=utcnow(),
                               minutes=round(minutes, 1), reason=reason))
    del _pauses[:-MAX_PENDING]


def _apply(row: SourceHealth, event: _Event) -> None:
    started = _aware(row.window_started_at)
    if started is None or event.at - started > WINDOW:
        row.window_started_at = event.at
        row.calls = 0
        row.timeouts = 0
    row.calls = (row.calls or 0) + 1
    if event.timed_out:
        row.timeouts = (row.timeouts or 0) + 1
        row.consecutive_timeouts = (row.consecutive_timeouts or 0) + 1
        row.last_timeout_at = event.at
        row.last_timeout_series = event.series[:200]
    else:
        row.consecutive_timeouts = 0
        row.last_ok_at = event.at


async def flush() -> None:
    """Scheduled: write the buffered results."""
    await _flush_pauses()
    if not _pending:
        return
    batch = {name: events for name, events in _pending.items() if events}
    _pending.clear()
    if not batch:
        return
    try:
        async with session_scope() as session:
            for name, events in batch.items():
                row = await session.get(SourceHealth, name)
                if row is None:
                    row = SourceHealth(source_name=name, calls=0, timeouts=0, consecutive_timeouts=0)
                    session.add(row)
                for event in events:
                    _apply(row, event)
            await session.commit()
    except Exception:
        # keep the results for the next try rather than losing them, still
        # within the limit, keeping the newest (review M-23)
        for name, events in batch.items():
            kept = _pending.setdefault(name, [])
            kept[:0] = events
            del kept[:-MAX_PENDING]
        log.exception("could not save source timeout statistics")


async def _flush_pauses() -> None:
    if not _pauses:
        return
    batch = list(_pauses)
    _pauses.clear()
    try:
        from sqlalchemy import delete

        async with session_scope() as session:
            session.add_all(batch)
            await session.execute(delete(SourcePause).where(
                SourcePause.started_at < utcnow() - PAUSE_RETENTION))
            await session.commit()
    except Exception:
        _pauses[:0] = [SourcePause(source_name=p.source_name, started_at=p.started_at,
                                   minutes=p.minutes, reason=p.reason) for p in batch]
        del _pauses[:-MAX_PENDING]
        log.exception("could not save source pauses")


@dataclass
class Suggestion:
    source_name: str
    timeouts: int
    calls: int
    consecutive: int
    last_series: str


def suggestions(rows: list[SourceHealth], enabled: set[str], now: datetime | None = None) -> list[Suggestion]:
    """Enabled sources that keep timing out, worst first."""
    now = now or utcnow()
    out: list[Suggestion] = []
    for row in rows:
        if row.source_name not in enabled:
            continue
        started = _aware(row.window_started_at)
        recent = started is not None and now - started <= WINDOW
        calls = row.calls if recent else 0
        timeouts = row.timeouts if recent else 0
        mostly = calls >= MIN_CALLS and timeouts >= TIMEOUT_SHARE * calls
        # review M-24: an old streak (the source hasn't been asked since)
        # is not a current problem
        last_timeout = _aware(row.last_timeout_at)
        streak = (
            (row.consecutive_timeouts or 0) >= STREAK
            and last_timeout is not None and now - last_timeout <= WINDOW
        )
        if mostly or streak:
            out.append(Suggestion(
                row.source_name, timeouts, calls, row.consecutive_timeouts or 0,
                row.last_timeout_series or "",
            ))
    return sorted(out, key=lambda s: (-s.consecutive, -s.timeouts))


async def load(session) -> list[SourceHealth]:
    return list((await session.scalars(select(SourceHealth))).all())
