"""Fork: System → Cleanup → "Missing whole chapters".

Library-wide pass for the chapter_list rule "a file named for a whole
chapter proves it exists". Series whose list only has a source's decimals
(10.1, 10.2) can't match whole-chapter files (Ch. 0010) until chapter 10 is
added. A library scan now adds them; this pass shows which series and
chapters first (read-only), then scans just those series.

Nothing on disk changes: the scan only adds chapter rows and records which
file belongs to which chapter.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from ..db import session_scope
from ..models import Series
from . import tasks

log = logging.getLogger(__name__)


@dataclass
class RepairFinding:
    series_id: int
    title: str
    # {number, file}: whole chapters a scan adds, with the file proving each
    chapters: list[dict] = field(default_factory=list)


state: dict = {
    "running": False, "applying": False, "started_at": None, "finished_at": None,
    "scanned": 0, "total": 0, "findings": [], "skipped": [], "error": "",
    "applied_series": 0, "applied_chapters": 0, "apply_total": 0, "apply_done": 0,
}
_apply_task: asyncio.Task | None = None


def _plan(series: Series) -> list[tuple[float, str]]:
    """Blocking (folder listing): what a scan would add for this series."""
    from ..library.scanner import preview_whole_chapters, resolve_folders, resolve_volume_offsets

    if series.root_folder is None:
        return []
    root = Path(series.root_folder.path)
    folders = resolve_folders(root, series, [f.path for f in series.extra_folders])
    offsets = resolve_volume_offsets(root, series)
    active = [chapter for chapter in series.chapters if not chapter.excluded]
    return preview_whole_chapters(series, active, folders, offsets)


async def scan() -> None:
    """Background task: find series with whole chapters to add (read-only)."""
    state.update(running=True, started_at=datetime.now(timezone.utc), finished_at=None,
                 scanned=0, total=0, findings=[], skipped=[], error="",
                 applied_series=0, applied_chapters=0)
    try:
        async with session_scope() as session:
            ids = list((await session.scalars(
                select(Series.id).where(Series.deletion_pending.is_(False)).order_by(Series.sort_title)
            )).all())
        state["total"] = len(ids)
        for series_id in ids:
            async with session_scope() as session:
                series = await tasks._load_series(session, series_id)
                if series is not None:
                    reason = await tasks.library_root_unavailable(session, series)
                    if reason:
                        state["skipped"].append({"series_id": series_id, "title": series.title,
                                                 "reason": reason})
                    else:
                        try:
                            plan = await asyncio.to_thread(_plan, series)
                        except OSError as exc:
                            state["skipped"].append({"series_id": series_id, "title": series.title,
                                                     "reason": f"folder not readable: {exc}"})
                            plan = []
                        if plan:
                            state["findings"].append(RepairFinding(
                                series_id, series.title,
                                [{"number": number, "file": name} for number, name in plan],
                            ))
            state["scanned"] += 1
    except Exception as exc:
        log.exception("missing whole chapters scan failed")
        state["error"] = str(exc)
    finally:
        state["running"] = False
        state["finished_at"] = datetime.now(timezone.utc)
        log.info("missing whole chapters scan: %d series, %d chapters to add",
                 len(state["findings"]), sum(len(f.chapters) for f in state["findings"]))


async def _apply(series_ids: list[int]) -> None:
    """Scan each series (adds the chapters and adopts their files)."""
    state.update(applying=True, apply_total=len(series_ids), apply_done=0)
    try:
        for series_id in series_ids:
            async with tasks.series_lock(series_id), session_scope() as session:
                series = await tasks._load_series(session, series_id)
                if series is None or series.deletion_pending:
                    state["findings"] = [f for f in state["findings"] if f.series_id != series_id]
                    state["apply_done"] += 1
                    continue
                before = len(series.chapters)
                try:
                    scanned = await tasks.scan_series_folder(session, series)
                except Exception as exc:  # noqa: BLE001
                    log.warning("missing whole chapters: scan failed for series %d: %s", series_id, exc)
                    scanned = False
                if scanned:
                    added = len(series.chapters) - before
                    state["applied_series"] += 1
                    state["applied_chapters"] += max(added, 0)
                    log.info("missing whole chapters: added %d to %r", added, series.title)
                    state["findings"] = [f for f in state["findings"] if f.series_id != series_id]
            state["apply_done"] += 1
    except Exception as exc:
        log.exception("missing whole chapters apply failed")
        state["error"] = str(exc)
    finally:
        state["applying"] = False


def start_apply(series_ids: list[int] | None) -> bool:
    """Start scanning the chosen (or every listed) series; False when busy."""
    global _apply_task
    if state["running"] or state["applying"]:
        return False
    listed = [f.series_id for f in state["findings"]]
    chosen = listed if series_ids is None else [i for i in listed if i in set(series_ids)]
    if not chosen:
        return True
    state["applying"] = True  # before the task starts, so a second call is refused
    _apply_task = asyncio.create_task(_apply(chosen), name="chapter-repair-apply")
    return True


def snapshot() -> dict:
    out = dict(state)
    out["findings"] = [asdict(f) for f in state["findings"]]
    out["skipped"] = list(state["skipped"])
    return out
