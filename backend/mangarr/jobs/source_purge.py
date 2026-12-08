"""Fork: System → Cleanup → "Retired source cleanup".

A source that was turned off (Manga Ball) can still be linked to series and
own files it downloaded. Its other releases (another team's numbering,
split parts) are kept and labeled like any release; only junk goes:

- broken files: 0 bytes, or not a readable archive;
- volume archives it filed as a chapter (a whole volume saved as "8.1"):
  a file with at least 3× the series' typical page count (and 90+ pages);
- its links to series.

Read-only preview first. Applying works one series at a time under the
series and archive locks: a file is deleted only when no other chapter
points at it, its chapter is cleared (and removed when it is a decimal no
enabled source lists, so it isn't searched for again), and the links go.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sqlalchemy import delete, func, select

from ..db import session_scope
from ..models import Chapter, Series, SeriesSourceLink
from ..sources import registry
from . import tasks

log = logging.getLogger(__name__)

IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".jxl", ".bmp"}
REFERENCE_FILES = 12
VOLUME_FACTOR = 3.0
VOLUME_MIN_PAGES = 90


@dataclass
class PurgeFinding:
    series_id: int
    title: str
    linked: bool
    broken: list[dict] = field(default_factory=list)   # {id, number, file, reason}
    volumes: list[dict] = field(default_factory=list)  # {id, number, file, pages}
    typical_pages: float | None = None
    kept: int = 0  # other files from this source, kept as a release


state: dict = {
    "running": False, "applying": False, "source": "", "scanned": 0, "total": 0,
    "findings": [], "error": "", "apply_total": 0, "apply_done": 0,
    "deleted": 0, "cleared": 0, "removed": 0, "unlinked": 0, "skipped": [],
}
_task: asyncio.Task | None = None


def page_count(path: str) -> int | str:
    """Blocking: image count, or why the file is broken."""
    p = Path(path)
    try:
        if p.stat().st_size == 0:
            return "0 bytes"
    except OSError as exc:
        return f"missing ({exc.__class__.__name__})"
    if p.is_dir():
        return sum(1 for child in p.iterdir() if child.suffix.lower() in IMAGES)
    try:
        with zipfile.ZipFile(p) as archive:
            return sum(1 for name in archive.namelist() if Path(name).suffix.lower() in IMAGES)
    except (zipfile.BadZipFile, OSError) as exc:
        return f"not a readable archive ({exc.__class__.__name__})"


def _judge(series: Series, source: str) -> PurgeFinding | None:
    """Blocking (reads archive directories)."""
    linked = any(link.source_name == source for link in series.source_links)
    active = [c for c in series.chapters if not c.excluded and c.downloaded and c.file_path]
    own = [c for c in active if c.file_source == source]
    if not linked and not own:
        return None
    finding = PurgeFinding(series.id, series.title, linked)
    others = [c for c in active if c.file_source != source and float(c.number).is_integer()]
    reference = [page_count(c.file_path) for c in others[:REFERENCE_FILES]]
    counts = [n for n in reference if isinstance(n, int) and n > 0]
    typical = statistics.median(counts) if len(counts) >= 3 else None
    finding.typical_pages = typical
    for c in own:
        pages = page_count(c.file_path)
        name = Path(c.file_path).name
        if isinstance(pages, str):
            finding.broken.append({"id": c.id, "number": c.number, "file": name, "reason": pages})
        elif pages == 0:
            finding.broken.append({"id": c.id, "number": c.number, "file": name, "reason": "no images"})
        elif typical and pages >= VOLUME_FACTOR * typical and pages >= VOLUME_MIN_PAGES:
            finding.volumes.append({"id": c.id, "number": c.number, "file": name, "pages": pages})
        else:
            finding.kept += 1
    if not finding.linked and not finding.broken and not finding.volumes:
        return None
    return finding


async def retired_sources() -> list[dict]:
    """Sources that are turned off but still linked or still own files."""
    async with session_scope() as session:
        values = await registry.apply_settings(session)
        enabled = {src.name for src in registry.enabled_direct_sources(values)}
        links = dict((await session.execute(
            select(SeriesSourceLink.source_name, func.count()).group_by(SeriesSourceLink.source_name)
        )).all())
        files = dict((await session.execute(
            select(Chapter.file_source, func.count())
            .where(Chapter.file_source != "", Chapter.downloaded.is_(True))
            .group_by(Chapter.file_source)
        )).all())
    names = {**{n: 0 for n in links}, **{n: 0 for n in files}}
    out = []
    for name in sorted(names):
        if name in enabled or name in {"nyaa", "torrent", "manual"}:
            continue
        out.append({"name": name, "label": registry.display_name(name),
                    "links": links.get(name, 0), "files": files.get(name, 0)})
    return out


async def scan(source: str) -> None:
    state.update(running=True, source=source, scanned=0, total=0, findings=[], error="",
                 deleted=0, cleared=0, removed=0, unlinked=0, skipped=[])
    try:
        async with session_scope() as session:
            ids = set((await session.scalars(
                select(SeriesSourceLink.series_id).where(SeriesSourceLink.source_name == source)
            )).all())
            ids |= set((await session.scalars(
                select(Chapter.series_id).where(Chapter.file_source == source)
            )).all())
        state["total"] = len(ids)
        for series_id in sorted(ids):
            async with session_scope() as session:
                series = await tasks._load_series(session, series_id)
                if series is not None:
                    reason = await tasks.library_root_unavailable(session, series)
                    if reason:
                        state["skipped"].append({"series_id": series_id, "title": series.title,
                                                 "reason": reason})
                    else:
                        finding = await asyncio.to_thread(_judge, series, source)
                        if finding is not None:
                            state["findings"].append(finding)
            state["scanned"] += 1
    except Exception as exc:
        log.exception("retired source scan failed")
        state["error"] = str(exc)
    finally:
        state["running"] = False
        log.info("retired source %s: %d series, %d broken, %d volume archives", source,
                 len(state["findings"]), sum(len(f.broken) for f in state["findings"]),
                 sum(len(f.volumes) for f in state["findings"]))


async def _clean_series(finding: PurgeFinding, source: str, values: dict[str, str]) -> dict:
    """Re-judge, then delete junk files, clear/remove their chapters, unlink."""
    from ..metadata_issues import detect_series_issues, manual_archive_lock

    done = {"deleted": 0, "cleared": 0, "removed": 0, "unlinked": 0}
    async with tasks.series_lock(finding.series_id), manual_archive_lock, session_scope() as session:
        series = await tasks._load_series(session, finding.series_id)
        if series is None:
            return done
        if await tasks.library_root_unavailable(session, series):
            return done
        current = await asyncio.to_thread(_judge, series, source)
        targets = {}
        if current is not None:
            targets = {item["id"]: item for item in (*current.broken, *current.volumes)}
        enabled = {src.name for src in registry.enabled_direct_sources(values)}
        by_id = {c.id: c for c in series.chapters}
        remove_ids = []
        for chapter_id in targets:
            chapter = by_id.get(chapter_id)
            if chapter is None or chapter.file_source != source or not chapter.file_path:
                continue
            path = chapter.file_path
            sharers = await session.scalar(
                select(func.count()).select_from(Chapter).where(Chapter.file_path == path)
            )
            if sharers and sharers > 1:
                continue  # another chapter uses this file
            try:
                await asyncio.to_thread(lambda: Path(path).unlink(missing_ok=True))
            except OSError as exc:
                log.warning("retired source cleanup: could not delete %s: %s", path, exc)
                continue
            done["deleted"] += 1
            chapter.downloaded = False
            chapter.file_path = ""
            listed = {n for n in (chapter.available_sources or "").split(",") if n} & enabled
            if not float(chapter.number).is_integer() and not listed:
                remove_ids.append(chapter.id)
            else:
                done["cleared"] += 1
        await session.flush()
        if remove_ids:
            from .chapter_cleanup import _remove_rows
            done["removed"] = await _remove_rows(session, series.id, remove_ids)
        result = await session.execute(delete(SeriesSourceLink).where(
            SeriesSourceLink.series_id == series.id, SeriesSourceLink.source_name == source,
        ))
        done["unlinked"] = result.rowcount or 0
        await session.commit()
        if done["deleted"]:
            await detect_series_issues(session, series)
            await session.commit()
    if done["deleted"]:
        from .. import kavita_sync
        kavita_sync.notify(values, finding.series_id, "retired source cleanup")
    return done


async def _apply(series_ids: list[int], source: str) -> None:
    state.update(applying=True, apply_total=len(series_ids), apply_done=0)
    try:
        async with session_scope() as session:
            values = await registry.apply_settings(session)
        wanted = set(series_ids)
        for finding in [f for f in state["findings"] if f.series_id in wanted]:
            try:
                done = await _clean_series(finding, source, values)
            except Exception as exc:  # noqa: BLE001
                log.warning("retired source cleanup failed for series %d: %s", finding.series_id, exc)
                done = None
            if done is not None:
                for key, value in done.items():
                    state[key] += value
                state["findings"] = [f for f in state["findings"] if f.series_id != finding.series_id]
            state["apply_done"] += 1
    except Exception as exc:
        log.exception("retired source cleanup failed")
        state["error"] = str(exc)
    finally:
        state["applying"] = False
        log.info("retired source %s cleanup: %d files deleted, %d chapters cleared, %d removed, "
                 "%d links removed", source, state["deleted"], state["cleared"], state["removed"],
                 state["unlinked"])


def busy() -> bool:
    return state["running"] or state["applying"]


def start_scan(source: str) -> bool:
    global _task
    if busy():
        return False
    state["running"] = True
    _task = asyncio.create_task(scan(source), name="retired-source-scan")
    return True


def start_apply(series_ids: list[int] | None) -> bool:
    global _task
    if busy():
        return False
    listed = [f.series_id for f in state["findings"]]
    chosen = listed if series_ids is None else [i for i in listed if i in set(series_ids)]
    if not chosen:
        return True
    state["applying"] = True
    _task = asyncio.create_task(_apply(chosen, state["source"]), name="retired-source-apply")
    return True


def snapshot() -> dict:
    out = dict(state)
    out["findings"] = [asdict(f) for f in state["findings"]]
    out["skipped"] = list(state["skipped"])
    return out
