"""Fork: persistent, retried Kavita scan requests (Kavita review KAV-01..08).

Whenever mangarr changes a series' files it records the series here
(`request_scan`). A scheduled job (`process_queue`) sends the scans:

- debounced: a burst of imports for one series is one scan, and a series is
  rescanned at most every RESCAN_SECONDS — but never later than
  MAX_DEFER_SECONDS after its first unsent request, so a steady stream of
  imports can't postpone the scan forever (KAV-06, KAV-08);
- one row per series, so duplicates collapse (KR-08);
- stored in the database, so a restart loses nothing (KAV-04);
- retried with growing waits, capped at an hour, when Kavita can't be
  reached (KAV-03);
- held back while mangarr is writing that series' files (KAV-05);
- sent as a series scan whenever Kavita knows the series — found by its
  folder, else by title, then remembered — and as a library scan only for a
  series Kavita has never seen, at most once per LIBRARY_SCAN_SECONDS per
  library (KAV-01, KAV-02).

Kavita failures never touch the import that asked for the scan (KR-14).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from . import kavita, settings_service
from .db import session_scope
from .models import KavitaSync, Series

log = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 15.0
RESCAN_SECONDS = 300.0
MAX_DEFER_SECONDS = 600.0
LIBRARY_SCAN_SECONDS = 600.0
BUSY_RETRY_SECONDS = 15.0
BACKOFF_FIRST_SECONDS = 60.0
BACKOFF_MAX_SECONDS = 3600.0
BATCH = 50

# library id -> when mangarr last asked Kavita to scan it
_library_scanned_at: dict[int, datetime] = {}
# keeps fire-and-forget request tasks alive until they finish
_tasks: set[asyncio.Task] = set()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def backoff(attempts: int) -> timedelta:
    seconds = BACKOFF_FIRST_SECONDS * (2 ** max(0, attempts - 1))
    return timedelta(seconds=min(seconds, BACKOFF_MAX_SECONDS))


def _due(row: KavitaSync, now: datetime) -> datetime:
    due = now + timedelta(seconds=DEBOUNCE_SECONDS)
    last = _aware(row.last_scan_at)
    if last is not None:
        due = max(due, last + timedelta(seconds=RESCAN_SECONDS))
    first = _aware(row.first_requested_at) or now
    return min(due, first + timedelta(seconds=MAX_DEFER_SECONDS))


async def request_scan(series_id: int, reason: str = "import", immediate: bool = False) -> None:
    """Record that a series' files changed. Call after the change is
    committed; it opens its own session."""
    now = utcnow()
    async with session_scope() as session:
        row = await session.get(KavitaSync, series_id)
        if row is None:
            row = KavitaSync(series_id=series_id, generation=0, attempts=0)
            session.add(row)
        if not row.pending:
            row.pending = True
            row.first_requested_at = now
            row.attempts = 0
            row.last_error = ""
            row.reason = ""
        row.generation = (row.generation or 0) + 1
        reasons = [r for r in (row.reason or "").split(", ") if r]
        if reason and reason not in reasons:
            reasons.append(reason)
        row.reason = ", ".join(reasons)[:200]
        if immediate:
            row.due_at = now
            row.attempts = 0
        elif row.attempts:
            # failing: keep the backoff instead of hammering Kavita
            row.due_at = max(_aware(row.due_at) or now, _due(row, now))
        else:
            row.due_at = _due(row, now)
        await session.commit()


def notify(values: dict[str, str], series_id: int, reason: str = "import") -> None:
    """Fire-and-forget `request_scan` for code that can't await it. Does
    nothing unless the Kavita connection is configured."""
    if not kavita.is_configured(values):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_request_logged(series_id, reason))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _request_logged(series_id: int, reason: str) -> None:
    try:
        await request_scan(series_id, reason)
    except Exception:  # must never break the caller's import
        log.exception("could not queue a Kavita scan for series %d", series_id)


async def drain(timeout: float = 5.0) -> None:
    """Review KAV-R02: at shutdown, give queued-but-unsaved requests a moment
    to reach the database instead of dropping them."""
    if not _tasks:
        return
    done, pending = await asyncio.wait(set(_tasks), timeout=timeout)
    if pending:
        log.warning("%d Kavita scan request(s) not saved before shutdown", len(pending))


# ------------------------------------------------------------------ sending

@dataclass
class _Job:
    series_id: int
    generation: int
    root_folder_id: int | None
    root_path: str
    relative: str
    titles: list[str]
    kavita_library_id: int | None
    kavita_series_id: int | None


@dataclass
class _Result:
    status: str  # done | defer | error
    library_id: int | None = None
    series_id: int | None = None
    kind: str = ""
    error: str = ""
    retry_at: datetime | None = None
    forget_series_id: bool = False


class _Defer(Exception):
    def __init__(self, until: datetime):
        self.until = until


def _titles(series: Series) -> list[str]:
    # the same names _notify_kavita always offered: never alternate titles,
    # which could match an unrelated series
    out: list[str] = []
    for title in (series.title, series.folder_name, getattr(series, "provider_title", "")):
        title = (title or "").strip()
        if title and title not in out:
            out.append(title)
    return out


async def process_queue() -> None:
    """Scheduled: send every due scan."""
    from .jobs.tasks import _load_series, series_lock
    from .library.scanner import resolve_folders

    now = utcnow()
    async with session_scope() as session:
        values = await settings_service.get_all(session)
        if not kavita.is_configured(values):
            return
        rows = (await session.scalars(
            select(KavitaSync)
            .where(KavitaSync.pending.is_(True), KavitaSync.due_at <= now)
            .order_by(KavitaSync.due_at)
            .limit(BATCH)
        )).all()
        jobs: list[_Job] = []
        for row in rows:
            if series_lock(row.series_id).locked():
                # its files are being written right now
                row.due_at = now + timedelta(seconds=BUSY_RETRY_SECONDS)
                continue
            series = await _load_series(session, row.series_id)
            if series is None or series.root_folder is None:
                row.pending = False
                row.last_error = "series no longer exists" if series is None else "series has no root folder"
                continue
            root = series.root_folder.path
            primary = resolve_folders(Path(root), series, [])[0]
            try:
                relative = str(primary.relative_to(root))
            except ValueError:
                relative = primary.name
            jobs.append(_Job(
                series_id=row.series_id, generation=row.generation,
                root_folder_id=series.root_folder_id, root_path=root,
                relative=relative,
                titles=_titles(series),
                kavita_library_id=row.kavita_library_id, kavita_series_id=row.kavita_series_id,
            ))
        await session.commit()
    if not jobs:
        return
    results = await _send(values, jobs, now)
    await _store(results, jobs, now)


async def _send(values: dict[str, str], jobs: list[_Job], now: datetime) -> dict[int, _Result]:
    from .jobs.tasks import series_lock

    client = kavita.KavitaClient(values["kavita_url"].strip(), values["kavita_api_key"].strip())
    results: dict[int, _Result] = {}
    try:
        try:
            libraries = await client.libraries()
        except kavita.KavitaError as exc:
            return {job.series_id: _Result("error", error=str(exc)) for job in jobs}
        by_id = {lib.id: lib for lib in libraries}
        scanned_now: set[int] = set()
        for job in jobs:
            # review KAV-R01: the series may have become busy since the batch
            # was prepared — check again right before asking Kavita
            if series_lock(job.series_id).locked():
                results[job.series_id] = _Result(
                    "defer", retry_at=now + timedelta(seconds=BUSY_RETRY_SECONDS),
                )
                continue
            try:
                results[job.series_id] = await _send_one(client, values, by_id, libraries, job, now, scanned_now)
            except _Defer as wait:
                results[job.series_id] = _Result("defer", retry_at=wait.until)
            except kavita.KavitaError as exc:
                results[job.series_id] = _Result(
                    "error", error=str(exc),
                    # a remembered id that Kavita refuses may be stale: look it
                    # up again next time
                    forget_series_id=job.kavita_series_id is not None,
                )
            except Exception as exc:  # noqa: BLE001 — one bad row must not stop the rest
                log.exception("Kavita scan for series %d failed unexpectedly", job.series_id)
                results[job.series_id] = _Result("error", error=f"{type(exc).__name__}: {exc}")
    finally:
        await client.close()
    return results


async def _send_one(client, values, by_id, libraries, job: _Job, now, scanned_now: set[int]) -> _Result:
    library_id = await kavita.resolve_library_id(
        client, values, job.root_folder_id, job.root_path, libraries,
    )
    if library_id is None:
        raise kavita.KavitaError(
            f"no single Kavita library matches root folder {job.root_path}; "
            "map it in Settings → Kavita"
        )
    library = by_id.get(library_id)
    series_scan = values.get("kavita_scan_mode", "series") == "series"
    kavita_id = job.kavita_series_id if job.kavita_library_id == library_id else None
    if series_scan and kavita_id is None:
        folder = kavita.kavita_series_folder(
            values, job.root_folder_id, job.root_path, job.relative, library,
        )
        if folder:
            kavita_id = await client.find_series_by_folder(library_id, folder)
        if kavita_id is None:
            kavita_id = await client.find_series_id(library_id, job.titles)
    if series_scan and kavita_id is not None:
        await client.scan_series(library_id, kavita_id)
        log.info("requested Kavita scan of series %d (mangarr series %d)", kavita_id, job.series_id)
        return _Result("done", library_id=library_id, series_id=kavita_id, kind="series")
    # new to Kavita (or library mode): one library scan covers it
    if library_id in scanned_now:
        return _Result("done", library_id=library_id, kind="library")
    last = _library_scanned_at.get(library_id)
    if last is not None and now - last < timedelta(seconds=LIBRARY_SCAN_SECONDS):
        raise _Defer(last + timedelta(seconds=LIBRARY_SCAN_SECONDS))
    await client.scan_library(library_id)
    _library_scanned_at[library_id] = now
    scanned_now.add(library_id)
    log.info("requested Kavita scan of library %d (new series %d)", library_id, job.series_id)
    return _Result("done", library_id=library_id, kind="library")


async def _store(results: dict[int, _Result], jobs: list[_Job], now: datetime) -> None:
    generations = {job.series_id: job.generation for job in jobs}
    async with session_scope() as session:
        for series_id, result in results.items():
            row = await session.get(KavitaSync, series_id)
            if row is None:
                continue
            if result.status == "done":
                row.last_scan_at = now
                row.last_scan_kind = result.kind
                row.kavita_library_id = result.library_id
                if result.series_id is not None:
                    row.kavita_series_id = result.series_id
                row.attempts = 0
                row.last_error = ""
                if row.generation == generations[series_id]:
                    row.pending = False
                    row.reason = ""
                    row.first_requested_at = None
                else:
                    # more changes landed while this scan was sent
                    row.first_requested_at = now
                    row.due_at = _due(row, now)
            elif result.status == "defer":
                row.due_at = result.retry_at
            else:
                row.attempts = (row.attempts or 0) + 1
                row.last_error = result.error[:500]
                row.due_at = now + backoff(row.attempts)
                if result.forget_series_id:
                    row.kavita_series_id = None
                log.warning("Kavita scan for series %d failed (attempt %d): %s",
                            series_id, row.attempts, result.error)
        await session.commit()


# ------------------------------------------------------------------ status

async def status(session) -> list[dict]:
    """Pending and failed scans for System → Status (KR-12)."""
    rows = (await session.execute(
        select(KavitaSync, Series.title)
        .outerjoin(Series, Series.id == KavitaSync.series_id)
        .where((KavitaSync.pending.is_(True)) | (KavitaSync.last_error != ""))
        .order_by(KavitaSync.due_at)
    )).all()
    return [
        {
            "series_id": row.series_id, "title": title or f"(series {row.series_id})",
            "pending": row.pending, "reason": row.reason, "attempts": row.attempts or 0,
            "due_at": _aware(row.due_at), "last_error": row.last_error,
            "last_scan_at": _aware(row.last_scan_at), "last_scan_kind": row.last_scan_kind,
        }
        for row, title in rows
    ]
