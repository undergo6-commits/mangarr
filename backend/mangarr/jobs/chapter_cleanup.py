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

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, select, update

from ..chapter_authority import allowed_numbers, effective_mode
from ..chapter_list import active_span, fills_whole_gap, is_whole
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
    # Review M-18: chapters that were not removed and will not be on a retry
    # as things stand, with the reason: {number, reason}
    kept: list[dict] = field(default_factory=list)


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
    listed = {float(sc.number) for chapters in lists.values() for sc in chapters}
    span = active_span(allowed)
    numbers = {ch.number for ch in series.chapters if not ch.excluded}
    for ch in series.chapters:
        if ch.excluded or ch.number in allowed:
            continue
        if _whole_with_evidence(ch, numbers, listed, span):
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


def _whole_with_evidence(ch: Chapter, numbers: set[float], listed: set[float],
                         span: tuple[float, float] | None) -> bool:
    """Fork (chapter_list): a whole chapter added on real evidence stays —
    a file named for it inside the allowed span, or a source that lists it
    while the series also has its decimals."""
    if not is_whole(ch.number):
        return False
    if ch.downloaded and ch.file_path and span is not None and span[0] <= ch.number <= span[1]:
        return True
    others = numbers - {ch.number}
    return ch.number in listed and fills_whole_gap(ch.number, others)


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


async def _revalidate(session, finding: Finding) -> tuple[Series | None, Finding | str | None]:
    """Review M-15: judge the series again, now, under the caller's series
    lock. The scan may be old: the numbering mode, source priority, linked
    sources or the chapters themselves may have changed since."""
    series = await tasks._load_series(session, finding.series_id)
    if series is None or series.deletion_pending:
        return None, "the series no longer exists"
    values = await registry.apply_settings(session)
    if effective_mode(series, values) != "main" or not series.source_links:
        return series, "the series no longer uses main chapter-list mode"
    return series, await _judge(series, values)


def _keep_finding(finding: Finding) -> bool:
    return bool(finding.removable or finding.with_files or finding.kept)


def _drop_finding(finding: Finding) -> None:
    if not _keep_finding(finding):
        state["findings"] = [f for f in _findings() if f is not finding]


async def remove(series_ids: list[int] | None) -> int:
    """Remove the file-less extra chapters of the given (or all) findings."""
    removed = 0
    for finding in list(_findings()):
        if series_ids is not None and finding.series_id not in series_ids:
            continue
        if not finding.removable:
            continue
        async with tasks.series_lock(finding.series_id), session_scope() as session:
            _, current = await _revalidate(session, finding)
            if not isinstance(current, Finding):
                reason = current or "the series no longer has extra chapters"
                finding.kept.extend({"number": c["number"], "reason": reason} for c in finding.removable)
                finding.removable = []
                _drop_finding(finding)
                continue
            still_extra = {c["id"] for c in current.removable}
            wanted = [c for c in finding.removable if c["id"] in still_extra]
            for c in finding.removable:
                if c["id"] not in still_extra:
                    finding.kept.append({"number": c["number"], "reason": "no longer an extra chapter"})
            done = await _remove_rows(session, finding.series_id, [c["id"] for c in wanted])
            await session.commit()
            # Review M-18: what was skipped (downloading right now, or it got
            # a file meanwhile) stays listed so it can be retried
            gone = set((await session.scalars(
                select(Chapter.id).where(Chapter.id.in_([c["id"] for c in wanted]))
            )).all())
        removed += done
        finding.removable = [c for c in wanted if c["id"] in gone]
        _drop_finding(finding)
    log.info("chapter cleanup removed %d chapter(s)", removed)
    return removed


def _delete_file(path: Path, root: Path) -> str:
    """Runs in a worker thread (review M-16): '' when deleted, else why not."""
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return "file is outside the series' root folder"
    except OSError as exc:
        return f"file is not reachable: {exc}"
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not delete %s: %s", path, exc)
        return f"could not delete: {exc}"
    return ""


async def delete_files(series_id: int) -> int:
    """Delete the files of one series' extra chapters, then the chapters."""
    from ..metadata_issues import ArchiveOwnership, chapter_paths, filter_paths_for, manual_archive_lock

    finding = next((f for f in _findings() if f.series_id == series_id), None)
    if finding is None or not finding.with_files:
        return 0
    deleted: list[int] = []
    retry: list[dict] = []
    async with tasks.series_lock(series_id), manual_archive_lock, session_scope() as session:
        series, current = await _revalidate(session, finding)
        if not isinstance(current, Finding):
            reason = current or "the series no longer has extra chapters"
            finding.kept.extend({"number": c["number"], "reason": reason} for c in finding.with_files)
            finding.with_files = []
            _drop_finding(finding)
            return 0
        still_extra = {c["id"]: c["path"] for c in current.with_files}
        root = None
        if series.root_folder is not None:
            try:
                root = await asyncio.to_thread(lambda: Path(series.root_folder.path).resolve())
            except OSError:
                root = None
        # Review M-17: who else uses each file. A file is only deleted when
        # every chapter that points at it is one of these extras.
        paths = await chapter_paths(session)
        ownership = await asyncio.to_thread(lambda: ArchiveOwnership(filter_paths_for(series, paths)))
        targets = {c["id"]: c for c in finding.with_files}
        chapters = (await session.scalars(
            select(Chapter).where(Chapter.id.in_(list(targets)), Chapter.series_id == series_id)
        )).all()
        eligible: list[Chapter] = []
        for ch in chapters:
            item = targets[ch.id]
            # only the file both scans reported
            if ch.id not in still_extra or not ch.file_path or ch.file_path != item["path"] \
                    or still_extra[ch.id] != item["path"]:
                finding.kept.append({"number": item["number"], "reason": "no longer an extra chapter, or its file changed"})
                continue
            if root is None:
                retry.append(item)
                continue
            if ch.file_path in ownership.unavailable:
                retry.append(item)
                continue
            eligible.append(ch)

        def owners_of(ch: Chapter) -> set[int]:
            version = ownership.versions.get(ch.file_path)
            return ownership.owners.get(version[:2], set()) if version else set()

        # Review M-17: a file is deleted only when every chapter using it is
        # in the *final* plan. Dropping one chapter can make a file it shares
        # undeletable for the others, so repeat until nothing changes.
        plan = list(eligible)
        while True:
            planned = {ch.id for ch in plan}
            keep = [ch for ch in plan if not owners_of(ch) - planned]
            if len(keep) == len(plan):
                break
            plan = keep
        planned = {ch.id for ch in plan}
        for ch in eligible:
            if ch.id not in planned:
                finding.kept.append({
                    "number": targets[ch.id]["number"],
                    "reason": "file is shared with other chapters (volume archive)",
                })
        for ch in plan:
            item = targets[ch.id]
            problem = await asyncio.to_thread(_delete_file, Path(ch.file_path), root)
            if problem.startswith("file is outside"):
                finding.kept.append({"number": item["number"], "reason": problem})
                continue
            if problem:
                retry.append(item)
                continue
            deleted.append(ch.id)
        # Review M-16: no database write is pending while files are deleted;
        # the rows change only after every filesystem call is done
        for ch in plan:
            if ch.id in deleted:
                ch.downloaded = False
                ch.file_path = ""
        await session.flush()
        await _remove_rows(session, series_id, deleted)
        await session.commit()
    if deleted:
        # Fork (KR-11): Kavita drops the deleted files only after a rescan
        from .. import kavita_sync
        async with session_scope() as session:
            values = await registry.apply_settings(session)
        kavita_sync.notify(values, series_id, "chapter cleanup")
    # Review M-18: failed deletes stay listed for a retry
    finding.with_files = retry
    _drop_finding(finding)
    log.info("chapter cleanup deleted %d file(s) of series %d", len(deleted), series_id)
    return len(deleted)


def snapshot() -> dict:
    out = dict(state)
    out["findings"] = [asdict(f) for f in state["findings"]]
    out["skipped"] = list(state["skipped"])
    return out
