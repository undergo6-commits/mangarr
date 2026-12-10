"""Fork: System → Cleanup → "Rename library".

The per-series Rename for every series at once: a read-only preview first
(every file whose name differs from the naming template, with collisions
flagged), then renaming the selected series. Each series is planned again
just before its files move, under the same locks as the series page's
Rename, so the preview can't be applied stale. Files are renamed in place,
never overwritten and never deleted.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select

from .. import settings_service
from ..db import session_scope
from ..library.naming import templates_for
from ..library.rename import RenameItem, apply_renames, plan_renames
from ..models import Series
from . import tasks

log = logging.getLogger(__name__)

SAMPLE = 3


@dataclass
class RenameFinding:
    series_id: int
    title: str
    count: int
    conflicts: int
    sample: list[dict] = field(default_factory=list)  # {current, new}


state: dict = {
    "running": False, "applying": False, "started_at": None, "finished_at": None,
    "scanned": 0, "total": 0, "findings": [], "skipped": [], "error": "",
    "apply_total": 0, "apply_done": 0, "renamed": 0, "failed": 0, "collisions": 0,
}
# full preview per series, served on request (the snapshot stays small)
_items: dict[int, list[RenameItem]] = {}
_apply_task: asyncio.Task | None = None


def _plan(series: Series, values: dict[str, str]) -> list[RenameItem]:
    """Blocking (checks targets on disk)."""
    active = [chapter for chapter in series.chapters if not chapter.excluded]
    return plan_renames(series, active, *templates_for(series, values))


async def scan() -> None:
    """Background task: preview every series' renames (read-only)."""
    state.update(running=True, started_at=datetime.now(timezone.utc), finished_at=None,
                 scanned=0, total=0, findings=[], skipped=[], error="",
                 renamed=0, failed=0, collisions=0)
    _items.clear()
    try:
        async with session_scope() as session:
            values = await settings_service.get_all(session)
            ids = list((await session.scalars(
                select(Series.id).where(Series.deletion_pending.is_(False)).order_by(Series.sort_title)
            )).all())
        state["total"] = len(ids)
        for series_id in ids:
            async with session_scope() as session:
                series = await tasks._load_series(session, series_id)
                if series is not None and series.root_folder is not None:
                    reason = await tasks.library_root_unavailable(session, series)
                    if reason:
                        state["skipped"].append({"series_id": series_id, "title": series.title,
                                                 "reason": reason})
                    else:
                        try:
                            items = await asyncio.to_thread(_plan, series, values)
                        except OSError as exc:
                            state["skipped"].append({"series_id": series_id, "title": series.title,
                                                     "reason": f"folder not readable: {exc}"})
                            items = []
                        if items:
                            _items[series_id] = items
                            state["findings"].append(RenameFinding(
                                series_id, series.title, len(items),
                                sum(1 for item in items if item.conflict),
                                [{"current": i.current_name, "new": i.new_name} for i in items[:SAMPLE]],
                            ))
            state["scanned"] += 1
    except Exception as exc:
        log.exception("library rename preview failed")
        state["error"] = str(exc)
    finally:
        state["running"] = False
        state["finished_at"] = datetime.now(timezone.utc)
        log.info("library rename preview: %d series, %d files to rename",
                 len(state["findings"]), sum(f.count for f in state["findings"]))


def series_items(series_id: int) -> list[dict] | None:
    items = _items.get(series_id)
    if items is None:
        return None
    return [{"current": i.current_name, "new": i.new_name, "conflict": i.conflict,
             "folder": str(i.current_path).rsplit("/", 1)[0]} for i in items]


async def _rename_series(series_id: int, values: dict[str, str]) -> tuple[int, int, int]:
    """(renamed, collisions, failed) for one series, planned afresh."""
    from ..metadata_issues import detect_series_issues, manual_archive_lock, relocate_archive_issues

    async with tasks.series_lock(series_id), manual_archive_lock, session_scope() as session:
        series = await tasks._load_series(session, series_id)
        if series is None or series.root_folder is None:
            return 0, 0, 0
        if await tasks.library_root_unavailable(session, series):
            return 0, 0, 0
        title = series.title
        items = await asyncio.to_thread(_plan, series, values)
        active = {c.id: c for c in series.chapters if not c.excluded}
        outcomes = await asyncio.to_thread(apply_renames, items, active)
        renamed = [(o.item.current_path, o.item.new_path) for o in outcomes if o.status == "renamed"]
        if await relocate_archive_issues(session, series_id, renamed):
            await detect_series_issues(session, series)
        await session.commit()
        collisions = sum(1 for o in outcomes if o.status == "skipped-collision")
        failed = sum(1 for o in outcomes if o.status == "error")
        for o in outcomes:
            if o.status == "error":
                log.warning("rename failed: %s -> %s: %s", o.item.current_name, o.item.new_name, o.detail)
    if renamed:
        from .. import kavita_sync
        kavita_sync.notify(values, series_id, "renamed")
        log.info("library rename: %d file(s) renamed in %r", len(renamed), title)
    return len(renamed), collisions, failed


async def _apply(series_ids: list[int]) -> None:
    state.update(applying=True, apply_total=len(series_ids), apply_done=0,
                 renamed=0, failed=0, collisions=0)
    try:
        async with session_scope() as session:
            values = await settings_service.get_all(session)
        for series_id in series_ids:
            try:
                renamed, collisions, failed = await _rename_series(series_id, values)
            except Exception as exc:  # noqa: BLE001
                log.warning("library rename failed for series %d: %s", series_id, exc)
                renamed, collisions, failed = 0, 0, 1
            state["renamed"] += renamed
            state["collisions"] += collisions
            state["failed"] += failed
            if not failed:
                state["findings"] = [f for f in state["findings"] if f.series_id != series_id]
                _items.pop(series_id, None)
            state["apply_done"] += 1
    except Exception as exc:
        log.exception("library rename failed")
        state["error"] = str(exc)
    finally:
        state["applying"] = False
        log.info("library rename: %d renamed, %d collisions skipped, %d failed",
                 state["renamed"], state["collisions"], state["failed"])


def start_apply(series_ids: list[int] | None) -> bool:
    """Rename the chosen (or every listed) series; False when busy."""
    global _apply_task
    if state["running"] or state["applying"]:
        return False
    listed = [f.series_id for f in state["findings"]]
    wanted = None if series_ids is None else set(series_ids)
    chosen = [i for i in listed if wanted is None or i in wanted]
    if not chosen:
        return True
    state["applying"] = True
    _apply_task = asyncio.create_task(_apply(chosen), name="library-rename-apply")
    return True


def snapshot() -> dict:
    out = dict(state)
    out["findings"] = [asdict(f) for f in state["findings"]]
    out["skipped"] = list(state["skipped"])
    out["files"] = sum(f.count for f in state["findings"])
    return out
