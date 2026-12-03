"""Fork: System → Cleanup — find chapters that "main" chapter-list mode would
not have created (split parts like 154.1/154.2, another site's episode
numbering) and remove them.

Read-only scan first; removing is a separate, explicit step:
- chapters with no file are removed together (queued downloads for them are
  dropped, history is kept without the chapter link);
- chapters that have a file are only listed; deleting those files is a
  per-series action.

A series is skipped (never judged) unless every linked, enabled source
answered: a missing list could be the one that actually numbers the series.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select, update

from ..chapter_authority import allowed_numbers, effective_mode
from ..db import session_scope
from ..metadata.mangaupdates import provider as mangaupdates
from ..models import Chapter, Download, DownloadStatus, HistoryEvent, LibraryIssue, Series
from ..sources import registry
from . import tasks

log = logging.getLogger(__name__)


@dataclass
class Finding:
    series_id: int
    title: str
    numbering_source: str
    removable: list[dict] = field(default_factory=list)   # {id, number}
    with_files: list[dict] = field(default_factory=list)  # {id, number, path}


state: dict = {
    "running": False, "started_at": None, "finished_at": None,
    "scanned": 0, "total": 0, "skipped": [], "findings": [], "error": "",
}


def _findings() -> list[Finding]:
    return state["findings"]


async def _judge(series: Series, values: dict[str, str]) -> Finding | str | None:
    """A Finding, a skip reason, or None when nothing is wrong."""
    linked = {link.source_name: link for link in series.source_links}
    order = [src.name for src in registry.series_direct_sources(values, series)]
    lists = {}
    for name in order:
        link = linked.get(name)
        if link is None:
            continue
        try:
            lists[name] = await tasks._list_chapters_cached(
                registry.DIRECT_SOURCES[name], link.external_id, None, series,
            )
        except Exception as exc:  # noqa: BLE001
            return f"{name} did not answer ({type(exc).__name__})"
    mu = None
    if series.mangaupdates_id is not None:
        try:
            mu = set((await mangaupdates.get_release_data(series.mangaupdates_id)).chapters)
        except Exception as exc:  # noqa: BLE001
            return f"MangaUpdates did not answer ({type(exc).__name__})"
    top, allowed = allowed_numbers(lists, [n for n in order if n in lists], mu)
    if top is None and not mu:
        return "no source or MangaUpdates numbering to compare against"
    finding = Finding(series.id, series.title, top or "MangaUpdates")
    for ch in series.chapters:
        if ch.excluded or ch.number in allowed:
            continue
        if ch.downloaded and ch.file_path:
            finding.with_files.append({"id": ch.id, "number": ch.number, "path": ch.file_path})
        else:
            finding.removable.append({"id": ch.id, "number": ch.number})
    if not finding.removable and not finding.with_files:
        return None
    finding.removable.sort(key=lambda c: c["number"])
    finding.with_files.sort(key=lambda c: c["number"])
    return finding


async def scan() -> None:
    """Background task: judge every series that uses "main" mode."""
    state.update(running=True, started_at=datetime.now(timezone.utc), finished_at=None,
                 scanned=0, total=0, skipped=[], findings=[], error="")
    try:
        async with session_scope() as session:
            values = await registry.apply_settings(session)
            ids = list((await session.scalars(
                select(Series.id).where(Series.deletion_pending.is_(False)).order_by(Series.sort_title)
            )).all())
        state["total"] = len(ids)
        for series_id in ids:
            async with session_scope() as session:
                series = await tasks._load_series(session, series_id)
                if series is not None and effective_mode(series, values) == "main" and series.source_links:
                    result = await _judge(series, values)
                    if isinstance(result, Finding):
                        state["findings"].append(result)
                    elif isinstance(result, str):
                        state["skipped"].append({"series_id": series_id, "title": series.title, "reason": result})
            state["scanned"] += 1
    except Exception as exc:
        log.exception("chapter cleanup scan failed")
        state["error"] = str(exc)
    finally:
        state["running"] = False
        state["finished_at"] = datetime.now(timezone.utc)
        log.info("chapter cleanup scan: %d series with extra chapters, %d skipped",
                 len(state["findings"]), len(state["skipped"]))


async def _remove_rows(session, series_id: int, chapter_ids: list[int]) -> int:
    """Delete chapter rows (rechecked: still no file, nothing downloading)."""
    busy = set((await session.scalars(
        select(Download.chapter_id).where(
            Download.chapter_id.in_(chapter_ids),
            Download.status.in_([DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]),
        )
    )).all())
    chapters = (await session.scalars(
        select(Chapter).where(Chapter.id.in_(chapter_ids), Chapter.series_id == series_id)
    )).all()
    ids = [ch.id for ch in chapters if ch.id not in busy and not (ch.downloaded and ch.file_path)]
    if not ids:
        return 0
    await session.execute(delete(Download).where(
        Download.chapter_id.in_(ids),
        Download.status.notin_([DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]),
    ))
    await session.execute(update(HistoryEvent).where(HistoryEvent.chapter_id.in_(ids)).values(chapter_id=None))
    await session.execute(delete(LibraryIssue).where(LibraryIssue.chapter_id.in_(ids)))
    await session.execute(delete(Chapter).where(Chapter.id.in_(ids)))
    return len(ids)


async def remove(series_ids: list[int] | None) -> int:
    """Remove the file-less extra chapters of the given (or all) findings."""
    removed = 0
    keep = []
    for finding in _findings():
        if series_ids is not None and finding.series_id not in series_ids:
            keep.append(finding)
            continue
        async with tasks.series_lock(finding.series_id), session_scope() as session:
            removed += await _remove_rows(session, finding.series_id, [c["id"] for c in finding.removable])
            await session.commit()
        finding.removable = []
        if finding.with_files:
            keep.append(finding)
    state["findings"] = keep
    log.info("chapter cleanup removed %d chapter(s)", removed)
    return removed


async def delete_files(series_id: int) -> int:
    """Delete the files of one series' extra chapters, then the chapters."""
    from ..metadata_issues import manual_archive_lock

    finding = next((f for f in _findings() if f.series_id == series_id), None)
    if finding is None or not finding.with_files:
        return 0
    deleted = 0
    async with tasks.series_lock(series_id), manual_archive_lock, session_scope() as session:
        series = await tasks._load_series(session, series_id)
        root = Path(series.root_folder.path).resolve() if series and series.root_folder else None
        targets = {c["id"]: c["path"] for c in finding.with_files}
        chapters = (await session.scalars(
            select(Chapter).where(Chapter.id.in_(list(targets)), Chapter.series_id == series_id)
        )).all()
        for ch in chapters:
            path = Path(ch.file_path)
            # only the file the scan reported, and only inside the series' root
            if not ch.file_path or ch.file_path != targets[ch.id] or root is None:
                continue
            try:
                path.resolve().relative_to(root)
            except ValueError:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("could not delete %s: %s", path, exc)
                continue
            ch.downloaded = False
            ch.file_path = ""
            deleted += 1
        await session.flush()
        await _remove_rows(session, series_id, list(targets))
        await session.commit()
    finding.with_files = []
    if not finding.removable:
        state["findings"] = [f for f in _findings() if f.series_id != series_id]
    log.info("chapter cleanup deleted %d file(s) of series %d", deleted, series_id)
    return deleted


def snapshot() -> dict:
    out = dict(state)
    out["findings"] = [asdict(f) for f in state["findings"]]
    out["skipped"] = list(state["skipped"])
    return out
