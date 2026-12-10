"""Library metadata issue listing, dismissal, and one-click remediation."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool

from .. import settings_service
from ..comicinfo import (
    ArchiveChanged, ComicInfoError, ComicInfoMetadata, parse_comicinfo_int, update_comicinfo,
)
from ..db import get_session
from ..jobs.tasks import series_lock
from ..metadata_issues import (
    ArchiveIneligible, ArchiveOwnership, chapter_paths, current_candidates, detect_series_issues,
    file_candidates, filename_conflicts_with_mapping, filter_paths_for, inspect_chapter_archive,
    inspect_series_archive, load_archive_ownership, load_series_archive_ownership,
    manual_archive_lock,
    metadata_identifies_volume, preserves_chapter_number_mapping, reconcile_candidates,
)
from ..models import Chapter, LibraryIssue, Series
from ..schemas import (
    ComicInfoOut,
    ComicInfoUpdateIn,
    IssueBulkResolveIn,
    IssueBulkStateIn,
    IssueBulkStateOut,
    IssueResolveIn,
    IssueScanOut,
    LibraryIssueOut,
)
from ..util import run_file_work

router = APIRouter(tags=["issues"])
log = logging.getLogger(__name__)


async def _series(session: AsyncSession, series_id: int) -> Series | None:
    return (await session.execute(
        select(Series)
        .options(
            selectinload(Series.chapters),
            selectinload(Series.root_folder),
            selectinload(Series.extra_folders),
        )
        .where(Series.id == series_id, Series.deletion_pending.is_(False))
    )).scalar_one_or_none()


async def _inspect(
    session: AsyncSession, series: Series, chapter_id: int,
    ownership: ArchiveOwnership | None = None,
) -> tuple[Chapter, Path, ComicInfoMetadata]:
    """`ownership` (fork): reuse one series-wide ownership index across the
    archives of one fix or batch instead of rebuilding it for each archive."""
    chapter = next((item for item in series.chapters if item.id == chapter_id), None)
    if chapter is None:
        raise HTTPException(404, "Chapter not found")
    try:
        if ownership is not None:
            path, info = await run_in_threadpool(
                lambda: inspect_series_archive(series, chapter, ownership),
            )
        else:
            paths = await chapter_paths(session)
            # fork: only the paths that can share an archive with this series
            path, info = await run_in_threadpool(
                lambda: inspect_chapter_archive(series, chapter, filter_paths_for(series, paths)),
            )
        return chapter, path, info
    except ArchiveIneligible as exc:
        raise HTTPException(400, str(exc)) from exc
    except ArchiveChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    except ComicInfoError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(400, "Chapter file is not available") from exc


def _normalized(value: str | int | None) -> str | None:
    return " ".join(str(value).split()) or None if value is not None else None


async def _write_archive(
    series: Series, chapter: Chapter, path: Path, current: ComicInfoMetadata,
    updates: dict[str, str | int | None],
) -> ComicInfoMetadata:
    value = updates.get("number", current.number)
    number = str(value) if value is not None else None
    tracked_numbers = {item.number for item in series.chapters if not item.excluded}
    disputed = filename_conflicts_with_mapping(chapter, path, tracked_numbers)
    if disputed:
        # The archive may belong to another chapter (or series), so only
        # archive-intrinsic edits are safe: removing an invalid Volume tag is.
        for field in ("series", "volume"):
            if field not in updates or _normalized(updates[field]) == _normalized(getattr(current, field)):
                continue
            if field == "volume" and updates[field] is None and parse_comicinfo_int(current.volume) is None:
                continue
            raise HTTPException(
                409,
                "The filename identifies a different tracked chapter. Correct the file mapping "
                f"or rename the archive before changing ComicInfo {field.title()}.",
            )
    if number != current.number:
        if disputed:
            raise HTTPException(
                409,
                "The filename identifies a different tracked chapter. Correct the file mapping "
                "or rename the archive before changing ComicInfo Number.",
            )
        if not preserves_chapter_number_mapping(chapter, path, number):
            raise HTTPException(
                409,
                "Mangarr uses ComicInfo Number to match this file. Keep it set to "
                f"chapter {chapter.number:g} or rename the file to identify that chapter before editing.",
            )
    if metadata_identifies_volume(chapter, path, number, updates.get("volume", current.volume)):
        raise HTTPException(
            409,
            "Set ComicInfo Number to "
            f"chapter {chapter.number:g} or rename the file to identify that chapter before setting Volume.",
        )
    try:
        return await run_file_work(update_comicinfo, path, updates, expected_revision=current.revision)
    except ArchiveChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    except ComicInfoError as exc:
        raise HTTPException(422, str(exc)) from exc


async def _recheck(
    session: AsyncSession, series: Series, paths: set[str] | None,
    ownership: ArchiveOwnership | None = None,
) -> None:
    """Fork: after a fix, recheck just the archives that changed when the
    rules allow it (Chapters only), else the whole series."""
    if paths is not None:
        after = await file_candidates(session, series, paths, ownership)
        if after is not None:
            await reconcile_candidates(session, series.id, after, only_paths=paths)
            return
    await detect_series_issues(session, series)


def _same_file(path: Path, before: tuple[int, int] | None) -> bool:
    """The archive is still the physical file the ownership index saw (an
    in-place edit keeps it; the full-copy fallback replaces it)."""
    try:
        current = path.stat()
    except OSError:
        return False
    return before == (current.st_dev, current.st_ino)


def _file_id(path: Path) -> tuple[int, int] | None:
    try:
        current = path.stat()
    except OSError:
        return None
    return current.st_dev, current.st_ino


async def _notify_reader(session: AsyncSession, series: Series) -> None:
    from ..jobs.tasks import _notify_kavita

    values = await settings_service.get_all(session)
    _notify_kavita(values, series, "metadata fix")


@router.get(
    "/series/{series_id}/chapters/{chapter_id}/comicinfo",
    response_model=ComicInfoOut,
)
async def get_chapter_comicinfo(
    series_id: int, chapter_id: int, session: AsyncSession = Depends(get_session)
):
    async with series_lock(series_id):
        series = await _series(session, series_id)
        if series is None:
            raise HTTPException(404, "Series not found")
        _, path, info = await _inspect(session, series, chapter_id)
        return ComicInfoOut(file_path=str(path), **info.__dict__)


@router.put(
    "/series/{series_id}/chapters/{chapter_id}/comicinfo",
    response_model=ComicInfoOut,
)
async def update_chapter_comicinfo(
    series_id: int,
    chapter_id: int,
    body: ComicInfoUpdateIn,
    session: AsyncSession = Depends(get_session),
):
    updates = body.model_dump(exclude={"revision"}, exclude_unset=True)
    if not updates:
        raise HTTPException(422, "No ComicInfo fields to update")
    async with series_lock(series_id), manual_archive_lock:
        series = await _series(session, series_id)
        if series is None:
            raise HTTPException(404, "Series not found")
        chapter, path, current = await _inspect(session, series, chapter_id)
        if current.revision != body.revision:
            raise HTTPException(409, "The chapter archive changed; reopen it and review the metadata")
        info = await _write_archive(series, chapter, path, current, updates)
        await detect_series_issues(session, series)
        await session.commit()
        await _notify_reader(session, series)
        return ComicInfoOut(file_path=str(path), **info.__dict__)


def _issue_out(issue: LibraryIssue, series_title: str, chapter_number: float | None):
    return LibraryIssueOut(
        id=issue.public_id,
        revision=issue.revision,
        series_id=issue.series_id,
        series_title=series_title,
        chapter_id=issue.chapter_id,
        chapter_number=chapter_number,
        kind=issue.kind,
        file_path=issue.file_path,
        field=issue.field,
        current_value=issue.current_value,
        suggested_value=issue.suggested_value,
        title=issue.title,
        detail=issue.detail,
        ignored=issue.ignored,
        created_at=issue.created_at,
        updated_at=issue.updated_at,
    )


@router.get("/issues", response_model=list[LibraryIssueOut])
async def list_issues(
    ignored: bool = Query(False),
    series_id: int | None = Query(None),
    session: AsyncSession = Depends(get_session),
):
    query = (
        select(LibraryIssue, Series.title, Chapter.number)
        .join(Series, Series.id == LibraryIssue.series_id)
        .outerjoin(
            Chapter, (Chapter.id == LibraryIssue.chapter_id) & (Chapter.series_id == LibraryIssue.series_id),
        )
        .where(LibraryIssue.ignored == ignored, Series.deletion_pending.is_(False))  # noqa: E712
        .order_by(LibraryIssue.updated_at.desc(), LibraryIssue.id.desc())
    )
    if series_id is not None:
        query = query.where(LibraryIssue.series_id == series_id)
    return [
        _issue_out(issue, title, number)
        for issue, title, number in (await session.execute(query)).all()
    ]


@router.post("/issues/scan", response_model=IssueScanOut)
async def scan_issues(session: AsyncSession = Depends(get_session)):
    series_ids = list((await session.scalars(select(Series.id).where(Series.deletion_pending.is_(False)))).all())
    ownership = await load_archive_ownership(session)
    await session.commit()
    for series_id in series_ids:
        async with series_lock(series_id):
            series = await _series(session, series_id)
            if series is not None:
                await detect_series_issues(session, series, ownership)
            await session.commit()
    counts = dict((await session.execute(
        select(LibraryIssue.ignored, func.count(LibraryIssue.id)).group_by(LibraryIssue.ignored)
    )).all())
    return IssueScanOut(active=counts.get(False, 0), ignored=counts.get(True, 0))


@asynccontextmanager
async def _locked_issue(session: AsyncSession, issue_id: str):
    series_id = await session.scalar(
        select(LibraryIssue.series_id)
        .join(Series, Series.id == LibraryIssue.series_id)
        .where(LibraryIssue.public_id == issue_id, Series.deletion_pending.is_(False))
    )
    if series_id is None:
        raise HTTPException(404, "Issue not found")
    async with series_lock(series_id):
        issue = await session.scalar(
            select(LibraryIssue)
            .join(Series, Series.id == LibraryIssue.series_id)
            .where(LibraryIssue.public_id == issue_id, Series.deletion_pending.is_(False))
        )
        if issue is None:
            raise HTTPException(404, "Issue not found")
        yield issue


@router.post("/issues/bulk-state", response_model=IssueBulkStateOut)
async def bulk_issue_state(body: IssueBulkStateIn, session: AsyncSession = Depends(get_session)):
    """Ignore (or move back to active) many issues in one call. Ids that no
    longer exist are skipped, since a scan can remove issues at any time."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(422, "No issue ids given")
    series_ids = (await session.scalars(
        select(LibraryIssue.series_id)
        .join(Series, Series.id == LibraryIssue.series_id)
        .where(LibraryIssue.public_id.in_(ids), Series.deletion_pending.is_(False))
        .distinct()
    )).all()
    updated = 0
    for series_id in series_ids:
        async with series_lock(series_id):
            issues = (await session.scalars(
                select(LibraryIssue)
                .join(Series, Series.id == LibraryIssue.series_id)
                .where(
                    LibraryIssue.series_id == series_id,
                    LibraryIssue.public_id.in_(ids),
                    Series.deletion_pending.is_(False),
                )
            )).all()
            for issue in issues:
                if issue.ignored != body.ignored:
                    issue.ignored = body.ignored
                    updated += 1
            await session.commit()
    return IssueBulkStateOut(updated=updated)


@router.post("/issues/{issue_id}/ignore", status_code=204)
async def ignore_issue(issue_id: str, session: AsyncSession = Depends(get_session)):
    async with _locked_issue(session, issue_id) as issue:
        issue.ignored = True
        await session.commit()


@router.post("/issues/{issue_id}/restore", status_code=204)
async def restore_issue(issue_id: str, session: AsyncSession = Depends(get_session)):
    async with _locked_issue(session, issue_id) as issue:
        issue.ignored = False
        await session.commit()


@router.post("/issues/{issue_id}/resolve", status_code=204)
async def resolve_issue(
    issue_id: str, body: IssueResolveIn, session: AsyncSession = Depends(get_session)
):
    started = time.monotonic()
    async with _locked_issue(session, issue_id) as issue, manual_archive_lock:
        locked = time.monotonic()
        if issue.ignored or body.revision != issue.revision:
            raise HTTPException(409, "The issue changed; review the current recommendation")
        series = await _series(session, issue.series_id)
        if series is None:
            raise HTTPException(409, "The affected series no longer exists")
        # Fork: with Chapters only, every rule is per file, so check just this
        # archive instead of every archive in the series
        scope = {issue.file_path}
        ownership = await load_series_archive_ownership(session, series)
        candidates = await file_candidates(session, series, scope, ownership)
        scoped = candidates is not None
        if not scoped:
            scope = None
            candidates = await current_candidates(session, series)
        if candidates is None:
            raise HTTPException(409, "The library files are unavailable; try again when they are accessible")
        candidate = next((
            item for item in candidates if item.chapter_id == issue.chapter_id
            and item.file_path == issue.file_path and item.field == issue.field
        ), None)
        if candidate is None or candidate.revision != body.revision:
            await reconcile_candidates(session, series.id, candidates, only_paths=scope)
            await session.commit()
            raise HTTPException(409, "The issue changed; review the current recommendation")
        chapter, path, info = await _inspect(session, series, candidate.chapter_id, ownership)
        if info.revision != candidate.archive_revision:
            raise HTTPException(409, "The chapter archive changed; scan issues again")
        before = _file_id(path)
        await _write_archive(series, chapter, path, info, {candidate.field: candidate.suggested_value})
        if not _same_file(path, before):
            ownership = None  # replaced by the full copy: index it again
        await session.delete(issue)
        # Fork: save first; re-detection reads every archive in the series
        # and must not hold SQLite's write lock while it does
        await session.commit()
        await _recheck(session, series, {candidate.file_path} if scoped else None, ownership)
        await session.commit()
        await _notify_reader(session, series)
        log.info("metadata fix applied to %r: waited %.1fs for locks, took %.1fs",
                 series.title, locked - started, time.monotonic() - locked)


@router.post("/issues/bulk-resolve")
async def bulk_resolve_issues(body: IssueBulkResolveIn, session: AsyncSession = Depends(get_session)):
    """Fork: apply the recommended fix of many issues. Issues are grouped by
    series so each series' archives are checked once before and once after,
    instead of twice per issue. An issue whose recommendation changed since
    it was listed is skipped, not applied."""
    ids = list(dict.fromkeys(body.ids))
    if not ids:
        raise HTTPException(422, "No issue ids given")
    rows = (await session.execute(
        select(LibraryIssue.public_id, LibraryIssue.series_id)
        .join(Series, Series.id == LibraryIssue.series_id)
        .where(LibraryIssue.public_id.in_(ids), Series.deletion_pending.is_(False))
    )).all()
    by_series: dict[int, list[str]] = {}
    for public_id, series_id in rows:
        by_series.setdefault(series_id, []).append(public_id)
    applied = skipped = 0
    errors: list[str] = []
    started = time.monotonic()
    # Fork: ask Kavita to rescan once the whole batch is written, so it isn't
    # reading the share while the fixes are still writing to it
    rescan: list[int] = []
    for done, (series_id, public_ids) in enumerate(by_series.items(), 1):
        if done % 25 == 0:
            log.info("bulk metadata fix: %d of %d series, %d applied, %d skipped (%.0fs)",
                     done, len(by_series), applied, skipped, time.monotonic() - started)
        async with series_lock(series_id), manual_archive_lock:
            series = await _series(session, series_id)
            if series is None:
                skipped += len(public_ids)
                continue
            issues = (await session.scalars(
                select(LibraryIssue).where(LibraryIssue.public_id.in_(public_ids))
            )).all()
            scope = {issue.file_path for issue in issues}
            # fork: one ownership index for the whole series in this batch
            ownership = await load_series_archive_ownership(session, series)
            candidates = await file_candidates(session, series, scope, ownership)
            scoped = candidates is not None
            if not scoped:
                candidates = await current_candidates(session, series)
            if candidates is None:
                skipped += len(issues)
                errors.append(f"{series.title}: library files are unavailable")
                continue
            touched: set[str] = set()
            # one archive write per chapter, with every accepted field
            per_chapter: dict[int, list] = {}
            for issue in issues:
                candidate = next((
                    item for item in candidates if item.chapter_id == issue.chapter_id
                    and item.file_path == issue.file_path and item.field == issue.field
                ), None)
                if issue.ignored or candidate is None or candidate.revision != issue.revision:
                    skipped += 1
                    continue
                per_chapter.setdefault(candidate.chapter_id, []).append((issue, candidate))
            for chapter_id, pairs in per_chapter.items():
                try:
                    if ownership is None:
                        ownership = await load_series_archive_ownership(session, series)
                    chapter, path, info = await _inspect(session, series, chapter_id, ownership)
                    if any(info.revision != candidate.archive_revision for _, candidate in pairs):
                        skipped += len(pairs)
                        continue
                    before = _file_id(path)
                    await _write_archive(series, chapter, path, info, {
                        candidate.field: candidate.suggested_value for _, candidate in pairs
                    })
                    if not _same_file(path, before):
                        ownership = None  # replaced by the full copy: index it again
                except HTTPException as exc:
                    skipped += len(pairs)
                    errors.append(f"{series.title}: {exc.detail}")
                    continue
                for issue, _ in pairs:
                    await session.delete(issue)
                # Review M-03: save now. Left pending, these deletes would be
                # flushed by the next chapter's first query and hold SQLite's
                # write lock while that chapter's archive is read and written
                # over the network share.
                await session.commit()
                applied += len(pairs)
                touched.add(pairs[0][1].file_path)
            await session.commit()
            if touched:
                await _recheck(session, series, touched if scoped else None, ownership)
                await session.commit()
                if series.root_folder_id is not None:
                    rescan.append(series.id)
    if rescan:
        from .. import kavita_sync

        values = await settings_service.get_all(session)
        for series_id in rescan:
            kavita_sync.notify(values, series_id, "metadata fix")
    log.info("bulk metadata fix finished: %d applied, %d skipped, %d series in %.0fs",
             applied, skipped, len(by_series), time.monotonic() - started)
    return {"applied": applied, "skipped": skipped, "errors": errors[:20]}
