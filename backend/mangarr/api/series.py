import asyncio
import logging
from collections.abc import Iterable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import Integer, case, cast, func, or_, select, text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .. import catalog_bridge, settings_service
from ..adding import (
    AddOptions,
    LibraryIndex,
    MetadataNotFound,
    SeriesExists,
    create_series,
    normalize_folder_name,
    start_refreshes,
)
from ..automation import RESOLVED_MODES, apply_monitor_mode, order_sources
from ..db import get_session, session_scope
from ..jobs.tasks import (
    REFRESHING,
    REMOVED_BY_USER,
    _notify_kavita,
    acquire_series_lock,
    merge_complete_volumes,
    refresh_series_full,
    series_lock,
    try_acquire_series_lock,
)
from ..library.move import MoveError, anchor_extra_folders, move_series_folder
from ..metadata_issues import (
    ArchiveOwnership, detect_series_issues, load_archive_ownership, manual_archive_lock,
    relocate_archive_issues,
)
from ..models import (
    Chapter, Download, DownloadKind, DownloadStatus, HistoryEvent, RootFolder, Series,
)
from ..release_schedule import cadence_label, release_schedule
from ..schemas import (
    AddSeriesIn,
    ApplyTitlePreferenceOut,
    ChapterMetadataIn,
    ChapterMonitorIn,
    ChapterOut,
    RelatedOut,
    RelatedTitleOut,
    SeriesBulkIn,
    SeriesBulkOut,
    SeriesBulkRefreshIn,
    SeriesDetailOut,
    SeriesEditorIn,
    SeriesEditorOut,
    SeriesEditorProblemOut,
    SeriesGroupOut,
    SeriesOut,
    SeriesUpdateIn,
    VolumeMergeOut,
)
from ..sources import registry
from ..titles import (
    compute_title_variants,
    english_title,
    pick_title,
    set_display_title,
    split_alt_titles,
)
from ..util import finish_before_cancel, is_special_chapter

log = logging.getLogger(__name__)

router = APIRouter(prefix="/series", tags=["series"])


class _Counts(NamedTuple):
    """Chapter tallies split so specials never count toward completion."""
    chapters: int = 0
    downloaded: int = 0
    specials: int = 0
    specials_downloaded: int = 0


def _count_chapters(chapters: Iterable[Chapter], series_monitored: bool = True) -> _Counts:
    """Fork: like Sonarr, a chapter you unmonitored and don't have (a
    creator's note, say) is not counted as missing while the series is
    monitored. An unmonitored series still counts every chapter."""
    totals = [0, 0, 0, 0]
    for c in chapters:
        if c.excluded:
            continue
        if series_monitored and not c.monitored and not c.downloaded:
            continue
        offset = 2 if is_special_chapter(c.number) else 0
        totals[offset] += 1
        if c.downloaded:
            totals[offset + 1] += 1
    return _Counts(*totals)


def _apply_counts(out: SeriesOut, counts: _Counts) -> None:
    out.chapter_count = counts.chapters
    out.downloaded_count = counts.downloaded
    out.special_count = counts.specials
    out.special_downloaded_count = counts.specials_downloaded


def _series_out(series: Series, counts: _Counts) -> SeriesOut:
    out = SeriesOut.model_validate(series)
    out.english_title = series.title_english or english_title(
        series.provider_title or series.title, split_alt_titles(series.alt_titles)
    )
    _apply_counts(out, counts)
    return out


def _is_content_source(name: str) -> bool:
    """A source that can serve chapters: a native one, or (fork) a Suwayomi
    source, whose name is suwa-<numeric id>."""
    from ..sources.suwayomi import PREFIX as SUWA_PREFIX

    if name in settings_service.CONTENT_SOURCE_NAMES:
        return True
    return name.startswith(SUWA_PREFIX) and name[len(SUWA_PREFIX):].lstrip("-").isdigit()


def _content_source_names(values: dict[str, str]) -> list[str]:
    """Enabled sources that can serve chapters, in global priority order
    (metadata-only sources such as VIZ are never grabbed from). Fork: includes
    Suwayomi sources, so a series can reorder or block them too."""
    return [
        src.name for src in registry.enabled_direct_sources(values)
        if _is_content_source(src.name)
    ]


def _check_source_names(names: list[str], field: str) -> None:
    unknown = [n for n in names if not _is_content_source(n)]
    if unknown:
        raise HTTPException(422, f"{field}: unknown source(s) {', '.join(unknown)}")


def _apply_monitoring(
    series: Series,
    monitored: bool | None,
    monitor_mode: str | None,
    monitor_from: float | None,
) -> None:
    """Apply a monitored toggle and/or monitoring mode, re-deriving every
    chapter's monitored flag when either changes. `series.chapters` must be
    loaded."""
    reapply_monitoring = False
    if monitored is not None and monitored != series.monitored:
        series.monitored = monitored
        # monitoring a series means wanting what its mode covers, so the
        # chapter flags follow the toggle (the next monitor pass grabs every
        # chapter the mode wants, not just ones added while monitored);
        # per-chapter toggles can then re-exclude individual chapters
        reapply_monitoring = True
    if monitor_mode is not None:
        if monitor_mode == "from_chapter":
            threshold = monitor_from if monitor_from is not None else series.monitor_from
            if threshold is None:
                raise HTTPException(422, "monitor_from is required for monitor_mode from_chapter")
            series.monitor_from = threshold
        elif monitor_mode not in RESOLVED_MODES:
            series.monitor_from = None
        # a derived threshold ("future", "latest volume") is re-resolved
        # against today's chapter list by apply_monitor_mode below
        series.monitor_mode = monitor_mode
        reapply_monitoring = True
    elif (
        monitor_from is not None
        and series.monitor_mode == "from_chapter"
        and monitor_from != series.monitor_from
    ):
        series.monitor_from = monitor_from
        reapply_monitoring = True
    if reapply_monitoring:
        apply_monitor_mode(series, series.chapters, resolve=monitor_mode is not None)


def _clean_lines(names: list[str]) -> str:
    """Join group names one per line, dropping blanks and repeats."""
    out: list[str] = []
    for name in names:
        name = " ".join(name.split())
        if name and name not in out:
            out.append(name)
    return "\n".join(out)


@router.get("", response_model=list[SeriesOut])
async def list_series(session: AsyncSession = Depends(get_session)):
    # the SQL mirror of util.is_special_chapter: a cast to INTEGER truncates the
    # fractional part, so a decimal chapter no longer equals its own number
    special = cast(Chapter.number, Integer) != Chapter.number
    downloaded = cast(Chapter.downloaded, Integer)
    counts: dict[int, _Counts] = {}
    rows = await session.execute(
        select(
            Chapter.series_id,
            func.sum(case((special, 0), else_=1)),
            func.sum(case((special, 0), else_=downloaded)),
            func.sum(case((special, 1), else_=0)),
            func.sum(case((special, downloaded), else_=0)),
        )
        .join(Series, Series.id == Chapter.series_id)
        .where(
            Chapter.excluded == False,  # noqa: E712
            # Fork: mirror of _count_chapters — skip unmonitored chapters you
            # don't have while the series is monitored
            or_(Chapter.downloaded == True, Chapter.monitored == True,  # noqa: E712
                Series.monitored == False),  # noqa: E712
        )
        .group_by(Chapter.series_id)
    )
    for series_id, *totals in rows.all():
        counts[series_id] = _Counts(*(int(t or 0) for t in totals))
    result = await session.execute(
        select(Series).where(Series.deletion_pending.is_(False)).order_by(Series.sort_title, Series.title)
    )
    return [
        _series_out(s, counts.get(s.id, _Counts()))
        for s in result.scalars().all()
    ]


@router.post("", response_model=SeriesDetailOut, status_code=201)
async def add_series(body: AddSeriesIn, session: AsyncSession = Depends(get_session)):
    if (body.mangaupdates_id is None) == (body.anilist_id is None):
        raise HTTPException(422, "Provide exactly one of mangaupdates_id or anilist_id")
    if body.monitor_mode == "from_chapter" and body.monitor_from is None:
        raise HTTPException(422, "monitor_from is required for monitor_mode from_chapter")
    opts = AddOptions(
        root_folder_id=body.root_folder_id,
        monitored=body.monitored,
        monitor_mode=body.monitor_mode,
        monitor_from=body.monitor_from,
        english_title=body.english_title,
        alt_titles=body.alt_titles,
        folder_name=body.folder_name,
        folder_pinned=body.folder_pinned,
        extra_folders=body.extra_folders,
    )
    try:
        series = await create_series(
            session, opts, anilist_id=body.anilist_id, mangaupdates_id=body.mangaupdates_id
        )
    except SeriesExists:
        raise HTTPException(409, "Series already in library") from None
    except MetadataNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    # link sources + fetch chapters in the background; "search now" adds queue
    # available missing chapters as soon as the library scan and metadata
    # refresh have run, instead of waiting for the next monitor interval.
    start_refreshes([series.id], grab_missing=body.search_now)
    return await get_series(series.id, session)


# ---------------------------------------------------------- library editor
# (declared before the /{series_id} routes, which would otherwise claim
# "editor" as a series id)

async def _series_in_order(session: AsyncSession, series_ids: list[int], *options) -> list[Series]:
    """The requested series that exist, in the order they were given."""
    result = await session.execute(select(Series).options(*options).where(
        Series.id.in_(series_ids), Series.deletion_pending.is_(False),
    ))
    by_id = {s.id: s for s in result.scalars().all()}
    return [by_id[i] for i in dict.fromkeys(series_ids) if i in by_id]


async def _change_root_folder(
    session: AsyncSession, series: Series, new_root: RootFolder, body: SeriesEditorIn,
) -> bool:
    """Apply monitoring edits and change the root, moving files when requested.

    Returns whether files moved. A MoveError leaves the root and files in place.
    """
    lock = (
        await try_acquire_series_lock(series.id)
        if body.move_files else await acquire_series_lock(series.id)
    )
    if lock is None:
        _apply_monitoring(series, body.monitored, body.monitor_mode, body.monitor_from)
        if series.root_folder_id == new_root.id:
            return False
        raise MoveError("the series is refreshing; try again once it finishes")
    try:
        async with manual_archive_lock:
            # Defer writes from bulk monitoring edits until the root change commits.
            with session.no_autoflush:
                # The bulk editor's preloaded paths can predate a rename or a
                # scan. Re-read the series and its mappings before changing them.
                current = await session.scalar(
                    select(Series)
                    .options(
                        selectinload(Series.chapters), selectinload(Series.extra_folders),
                        selectinload(Series.root_folder),
                    )
                    .where(Series.id == series.id, Series.deletion_pending.is_(False))
                    .execution_options(populate_existing=True)
                )
                if current is None:
                    raise MoveError("the series no longer exists")
                _apply_monitoring(current, body.monitored, body.monitor_mode, body.monitor_from)
                if current.root_folder_id == new_root.id:
                    return False
                if not body.move_files or current.root_folder is None:
                    if current.root_folder is not None:
                        anchor_extra_folders(current, Path(current.root_folder.path))
                    current.root_folder = new_root
                    await session.commit()
                    return False
                in_flight = await session.scalar(
                    select(Download.id).where(
                        Download.series_id == current.id,
                        Download.status.in_([
                            DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
                        ]),
                    ).limit(1)
                )
            if in_flight is not None:
                raise MoveError("downloads are in progress; move it once they finish")

            async def move_and_save() -> bool:
                old_root = Path(current.root_folder.path)
                old_paths = {chapter.id: chapter.file_path for chapter in current.chapters}
                moved = await move_series_folder(current, new_root)
                anchor_extra_folders(current, old_root)
                current.root_folder = new_root
                if moved:
                    renames = list(dict.fromkeys(
                        (old_paths[chapter.id], chapter.file_path)
                        for chapter in current.chapters
                        if old_paths[chapter.id] and old_paths[chapter.id] != chapter.file_path
                    ))
                    if await relocate_archive_issues(session, current.id, renames):
                        await detect_series_issues(session, current)
                await session.commit()
                return moved

            return await finish_before_cancel(asyncio.create_task(move_and_save()))
    finally:
        lock.release()


@router.put("/editor", response_model=SeriesEditorOut)
async def edit_series_bulk(body: SeriesEditorIn, session: AsyncSession = Depends(get_session)):
    """Change monitoring and/or the root folder of many series at once.
    A series that can't be moved is reported and left in its old root folder;
    the rest of the change still applies to it."""
    if body.monitor_mode == "from_chapter" and body.monitor_from is None:
        raise HTTPException(422, "monitor_from is required for monitor_mode from_chapter")
    new_root = None
    if body.root_folder_id is not None:
        new_root = await session.get(RootFolder, body.root_folder_id)
        if new_root is None:
            raise HTTPException(404, "Root folder not found")
    series_list = await _series_in_order(
        session, body.series_ids,
        selectinload(Series.chapters), selectinload(Series.extra_folders),
        selectinload(Series.root_folder),
    )
    values = await settings_service.get_all(session) if new_root and body.move_files else {}
    out = SeriesEditorOut(updated=0)
    for series in series_list:
        if new_root is not None:
            try:
                moved = await _change_root_folder(session, series, new_root, body)
            except MoveError as exc:
                out.problems.append(
                    SeriesEditorProblemOut(series_id=series.id, title=series.title, detail=str(exc))
                )
                continue
            if moved:
                out.moved += 1
                _notify_kavita(values, series, "moved")
        else:
            _apply_monitoring(series, body.monitored, body.monitor_mode, body.monitor_from)
        out.updated += 1
    await session.commit()
    if new_root is not None:
        for series in series_list:
            await ensure_series_folder(session, series.id)
    return out


async def ensure_series_folder(session: AsyncSession, series_id: int) -> Path | None:
    """Fork: create the series' folder in its root folder when it doesn't
    exist yet (a series with no files had no folder until its first
    download). Only the series folder is created, never the root itself.
    Problems are logged, never raised: the edit itself already succeeded."""
    series = await session.scalar(
        select(Series).options(selectinload(Series.root_folder)).where(Series.id == series_id))
    if series is None or series.root_folder is None or not series.folder_name:
        return None
    root = Path(series.root_folder.path)
    folder = root / series.folder_name
    try:
        if not await asyncio.to_thread(root.is_dir):
            log.warning("root folder %s is not reachable; %r's folder wasn't created", root, series.title)
            return None
        if not await asyncio.to_thread(folder.exists):
            await asyncio.to_thread(folder.mkdir)
            log.info("created series folder %s", folder)
    except OSError as exc:
        log.warning("couldn't create series folder %s: %s", folder, exc)
        return None
    return folder


@router.post("/editor/refresh", response_model=SeriesBulkOut, status_code=202)
async def refresh_series_bulk(
    body: SeriesBulkRefreshIn, session: AsyncSession = Depends(get_session)
):
    """Refresh many series in the background, one at a time; with
    search_missing, also queue the missing chapters their monitoring wants
    (an on-demand monitor pass)."""
    series_ids = [s.id for s in await _series_in_order(session, body.series_ids)]
    start_refreshes(series_ids, grab_missing=body.search_missing, only_monitored=True)
    return SeriesBulkOut(count=len(series_ids))


async def _cancel_direct_downloads(session: AsyncSession, series_ids: list[int]) -> None:
    """Stop a deleted series' direct downloads the way the queue's remove
    does (REMOVED_BY_USER), so the worker doesn't finish a chapter into a
    series that no longer exists. Torrents are left alone: whether removing
    a series should also remove its torrents and their data is a separate
    decision."""
    await session.execute(
        sa_update(Download)
        .where(
            Download.series_id.in_(series_ids),
            Download.kind == DownloadKind.DIRECT,
            Download.status.in_([
                DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
            ]),
        )
        .values(status=DownloadStatus.FAILED, error=REMOVED_BY_USER)
    )


@router.post("/editor/delete", response_model=SeriesBulkOut)
async def delete_series_bulk(body: SeriesBulkIn, session: AsyncSession = Depends(get_session)):
    """Remove many series from the library. Files on disk are kept."""
    deleted = 0
    for series_id in dict.fromkeys(body.series_ids):
        deleted += await _delete_series_locked(session, series_id)
    return SeriesBulkOut(count=deleted)


_deletions: dict[int, asyncio.Task[None]] = {}


def _schedule_deletion(series_id: int) -> None:
    if series_id not in _deletions:
        task = asyncio.create_task(_delete_when_free(series_id))
        _deletions[series_id] = task
        task.add_done_callback(lambda _: _deletions.pop(series_id, None))


async def resume_pending_deletions() -> None:
    async with session_scope() as session:
        pending = (await session.scalars(select(Series.id).where(Series.deletion_pending))).all()
    for series_id in pending:
        _schedule_deletion(series_id)


async def _delete_series_locked(session: AsyncSession, series_id: int) -> bool:
    """Delete one series after in-flight archive writes and imports finish.

    Repairs, downloads, and imports validate the series under its lock and
    write files before releasing it, so deletion must take the same lock.
    When the lock is busy, stop the series' downloads now and finish the
    deletion in the background instead of making the request wait.
    """
    series = await session.get(Series, series_id, populate_existing=True)
    if series is None:
        return False
    lock = series_lock(series_id)
    if lock.locked() or getattr(lock, "_waiters", None):
        series.deletion_pending = True
        await _cancel_direct_downloads(session, [series_id])
        await session.commit()
        _schedule_deletion(series_id)
        return True
    async with lock:
        series = await session.get(Series, series_id, populate_existing=True)
        if series is None:
            return False
        await _cancel_direct_downloads(session, [series.id])
        await session.delete(series)
        await session.commit()
        return True


async def _delete_when_free(series_id: int) -> None:
    try:
        async with series_lock(series_id), session_scope() as session:
            series = await session.get(Series, series_id)
            if series is not None and series.deletion_pending:
                await _cancel_direct_downloads(session, [series_id])
                await session.delete(series)
                await session.commit()
    except Exception:
        log.exception("deleting series %d failed", series_id)


@router.get("/{series_id}", response_model=SeriesDetailOut)
async def get_series(series_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Series)
        .options(selectinload(Series.chapters), selectinload(Series.source_links))
        .where(Series.id == series_id, Series.deletion_pending.is_(False))
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    out = SeriesDetailOut.model_validate(series)
    out.english_title = series.title_english or english_title(
        series.provider_title or series.title, split_alt_titles(series.alt_titles)
    )
    _apply_counts(out, _count_chapters(series.chapters, series.monitored))
    # fork: signs that the series is matched to the wrong metadata entry
    from .. import match_check

    owned = [c.number for c in series.chapters if c.downloaded and not c.excluded]
    origin_name, origin_label = (await match_check.origin_lookup(session)).get(
        series.root_folder_id, ("", ""))
    suspect = match_check.suspect_of(
        series, max(owned) if owned else None,
        [(link.source_name, link.external_title) for link in series.source_links],
        origin_name, origin_label, match_check.origin_missing(series.id),
    )
    out.match_warnings = suspect.reasons if suspect else []
    from ..catalog_identity import detail_of, identity_reason_text

    out.identity_state = series.identity_state if series.identity_key == match_check.match_key(series) else ""
    out.identity_reason = identity_reason_text(detail_of(series)) if out.identity_state else ""
    out.refreshing = series_id in REFRESHING
    out.global_source_order = _content_source_names(await settings_service.get_all(session))
    out.effective_source_order = order_sources(out.global_source_order, series)
    schedule = release_schedule(series.chapters, series.status)
    out.cadence_days = schedule.cadence_days
    out.cadence_label = cadence_label(schedule.cadence_days)
    out.last_released_at = schedule.last_released_at
    out.next_expected_at = schedule.next_expected_at
    return out


def _retitle(series: Series, title: str) -> bool:
    if not series.provider_title:
        series.provider_title = series.title
    return set_display_title(series, title)


def _apply_title_preference(series: Series, preference: str) -> bool:
    variants = {
        "english": series.title_english,
        "romaji": series.title_romaji,
        "native": series.title_native,
    }
    provider_title = series.provider_title or series.title
    if not any(variants.values()):
        variants = compute_title_variants(None, provider_title, split_alt_titles(series.alt_titles))
        series.title_english = variants["english"]
        series.title_romaji = variants["romaji"]
        series.title_native = variants["native"]
    return _retitle(series, pick_title(preference, variants, provider_title))


@router.post("/apply-title-preference", response_model=ApplyTitlePreferenceOut)
async def apply_title_preference(session: AsyncSession = Depends(get_session)):
    """Apply the preferred title language to all unlocked series."""
    async with manual_archive_lock:
        # Serialize with edits and refreshes before reading title locks.
        await session.execute(text("BEGIN IMMEDIATE"))
        values = await settings_service.get_all(session)
        pref = values.get("preferred_title_language", "provider")
        unlocked = await session.scalars(select(Series).where(
            Series.title_locked.is_(False), Series.deletion_pending.is_(False),
        ))
        retitled = [series.id for series in unlocked if _apply_title_preference(series, pref)]
        await session.commit()
    # Series recommendations compare against the title; refresh them per
    # series in lock order (series lock, then archive lock).
    ownership = await load_archive_ownership(session) if retitled else None
    for series_id in retitled:
        await _refresh_issues_when_free(session, series_id, ownership)
    return ApplyTitlePreferenceOut(count=len(retitled), updated=len(retitled))


@router.put("/{series_id}", response_model=SeriesDetailOut)
async def update_series(
    series_id: int, body: SeriesUpdateIn, session: AsyncSession = Depends(get_session)
):
    changes_layout = body.root_folder_id is not None or body.folder_name is not None
    changes_title = body.title is not None or body.title_locked is not None
    async with AsyncExitStack() as locks:
        if changes_layout:
            await locks.enter_async_context(series_lock(series_id))
        if changes_layout or changes_title:
            # A repair uses both the library layout and title to validate its
            # recommendation. Acquire archive locks before SQLite's write lock.
            await locks.enter_async_context(manual_archive_lock)
        await _apply_series_edit(series_id, body, session)
        if changes_layout:
            await ensure_series_folder(session, series_id)
            await _refresh_issues(session, series_id)
    if changes_title and not changes_layout:
        # A title edit must not wait behind a refresh holding the series.
        await _refresh_issues_when_free(session, series_id)
    return await get_series(series_id, session)


_issue_refreshes: set[asyncio.Task] = set()


async def _refresh_issues_when_free(
    session: AsyncSession, series_id: int, ownership: ArchiveOwnership | None = None,
) -> None:
    """Refresh warnings now if the series is idle, else once its holder finishes."""
    lock = series_lock(series_id)
    if not (lock.locked() or getattr(lock, "_waiters", None)):
        async with lock, manual_archive_lock:
            await _refresh_issues(session, series_id, ownership)
        return

    async def later() -> None:
        try:
            async with series_lock(series_id), manual_archive_lock, session_scope() as background:
                await _refresh_issues(background, series_id)
        except Exception:
            log.exception("refreshing metadata issues for series %d failed", series_id)

    task = asyncio.get_running_loop().create_task(later())
    _issue_refreshes.add(task)
    task.add_done_callback(_issue_refreshes.discard)


async def _refresh_issues(
    session: AsyncSession, series_id: int, ownership: ArchiveOwnership | None = None,
) -> None:
    """Recompute warnings after a title or layout change, under both locks."""
    series = await session.get(Series, series_id, populate_existing=True)
    if series is not None and not series.deletion_pending:
        await detect_series_issues(session, series, ownership)
        await session.commit()


async def _apply_series_edit(
    series_id: int, body: SeriesUpdateIn, session: AsyncSession,
) -> None:
    new_title = body.title.strip() if body.title is not None else None
    if new_title == "":
        raise HTTPException(422, "Title cannot be empty")
    if new_title is not None or body.title_locked is not None:
        await session.execute(text("BEGIN IMMEDIATE"))
    result = await session.execute(
        select(Series).options(selectinload(Series.chapters)).where(
            Series.id == series_id, Series.deletion_pending.is_(False),
        )
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    if new_title is not None:
        _retitle(series, new_title)
        series.title_locked = True
    elif body.title_locked is False:
        series.title_locked = False
        values = await settings_service.get_all(session)
        _apply_title_preference(series, values.get("preferred_title_language", "provider"))
    elif body.title_locked is True:
        series.title_locked = True
    if body.search_templates is not None:
        from ..sources.queries import validate_templates

        try:
            validate_templates(body.search_templates)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        series.search_templates = body.search_templates.strip()
    if body.search_title is not None:
        series.search_title = body.search_title.strip()
    _apply_monitoring(series, body.monitored, body.monitor_mode, body.monitor_from)
    if body.source_priority is not None:
        _check_source_names(body.source_priority, "source_priority")
        series.source_priority = ",".join(dict.fromkeys(body.source_priority))
    if body.blocked_sources is not None:
        _check_source_names(body.blocked_sources, "blocked_sources")
        # Review M-27: allowing a source again in Automation starts a fresh
        # failure count for the automatic per-series block
        from .. import source_report
        from ..automation import split_names

        allowed_again = set(split_names(series.blocked_sources)) - set(body.blocked_sources)
        source_report.note_unblocked(session, series.id, sorted(allowed_again),
                                     "allowed again in Automation")
        series.blocked_sources = ",".join(dict.fromkeys(body.blocked_sources))
    if body.preferred_groups is not None:
        series.preferred_groups = _clean_lines(body.preferred_groups)
    if body.blocked_groups is not None:
        series.blocked_groups = _clean_lines(body.blocked_groups)
    if body.upgrades_enabled is not None:
        series.upgrades_enabled = body.upgrades_enabled
    if body.upgrade_cutoff is not None:
        if body.upgrade_cutoff:
            _check_source_names([body.upgrade_cutoff], "upgrade_cutoff")
        series.upgrade_cutoff = body.upgrade_cutoff
    if body.merge_volumes is not None:
        series.merge_volumes = body.merge_volumes
    if body.chapter_list_mode is not None:
        if body.chapter_list_mode not in {"", "main", "all"}:
            raise HTTPException(422, "chapter_list_mode must be '', main or all")
        series.chapter_list_mode = body.chapter_list_mode
    if body.root_folder_id is not None:
        series.root_folder_id = body.root_folder_id
    if body.folder_name is not None:
        series.folder_name = await normalize_folder_name(session, series, body.folder_name)
        # an explicit folder edit is an explicit choice — pin it so the next
        # scan can't re-adopt a title-matching folder over it
        if body.folder_pinned is None:
            series.folder_pinned = True
    if body.folder_pinned is not None:
        series.folder_pinned = body.folder_pinned
    await session.commit()


@router.delete("/{series_id}", status_code=204)
async def delete_series(series_id: int, session: AsyncSession = Depends(get_session)):
    if not await _delete_series_locked(session, series_id):
        raise HTTPException(404, "Series not found")


class SeriesMatchIn(BaseModel):
    """Fork: point a series at a different metadata entry."""
    provider: str  # mangaupdates | anilist
    provider_id: str
    relink_sources: bool = True
    remove_missing_chapters: bool = True


# Fork: MangaUpdates search records carry no chapter count or full list of
# other names; Fix Match fetches the full entry for this many top results.
MATCH_DETAIL_RESULTS = 10


@router.get("/{series_id}/match-candidates")
async def match_candidates(
    series_id: int, q: str, provider: str = "mangaupdates",
    session: AsyncSession = Depends(get_session),
):
    """Fork: Fix Match search results with chapter counts, next to the
    highest chapter you have, so a too-short entry is easy to rule out."""
    from ..api.search import metadata_results
    from ..metadata.mangaupdates import provider as mangaupdates

    if provider not in {"mangaupdates", "anilist"}:
        raise HTTPException(422, "provider must be mangaupdates or anilist")
    highest = await session.scalar(
        select(func.max(Chapter.number)).where(
            Chapter.series_id == series_id,
            Chapter.downloaded == True,  # noqa: E712
            Chapter.excluded == False,  # noqa: E712
        )
    )
    results = await metadata_results(session, provider, q)
    if provider == "mangaupdates" and results:
        top = results[:MATCH_DETAIL_RESULTS]
        details = await asyncio.gather(
            *(mangaupdates.get_series(r.provider_id) for r in top), return_exceptions=True,
        )
        for result, meta in zip(top, details, strict=True):
            if isinstance(meta, BaseException) or meta is None:
                continue
            result.total_chapters = meta.total_chapters
            result.total_volumes = meta.total_volumes or result.total_volumes
            result.status = meta.status or result.status
            result.alt_titles = meta.alt_titles or result.alt_titles
            if not result.year:
                result.year = meta.year
    # fork: what the site this folder's files came from has, as a reference
    from .. import match_check, origin as origin_mod

    reference = None
    series = await session.scalar(
        select(Series).where(Series.id == series_id).options(selectinload(Series.source_links))
    )
    if series is not None:
        name, label = (await match_check.origin_lookup(session)).get(
            series.root_folder_id, ("", ""))
        if name:
            link = next((sl for sl in series.source_links if sl.source_name == name), None)
            listed = [
                number for number, sources in (await session.execute(
                    select(Chapter.number, Chapter.available_sources)
                    .where(Chapter.series_id == series_id)
                )).all()
                if name in (sources or "").split(",")
            ]
            reference = {
                "source": label,
                "title": link.external_title if link else origin_mod.folder_title(series),
                "linked": link is not None,
                "highest_listed": max(listed) if listed else None,
            }
    return {"highest_owned": highest, "origin": reference,
            "results": [r.model_dump() for r in results]}


@router.post("/{series_id}/match", status_code=202)
async def fix_series_match(
    series_id: int, body: SeriesMatchIn, session: AsyncSession = Depends(get_session)
):
    """Fork: "Fix match". Switch the series to another MangaUpdates or AniList
    entry; the refresh that follows brings its title, cover, description and
    chapter list. Optionally forget the download-source links (they were found
    with the old titles) and chapter rows that have no file. Files and the
    folder are never touched."""
    from ..jobs import chapter_cleanup, tasks as task_module

    if body.provider not in {"mangaupdates", "anilist"}:
        raise HTTPException(422, "provider must be mangaupdates or anilist")
    try:
        provider_id = int(body.provider_id)
    except ValueError:
        raise HTTPException(422, "provider_id must be a number") from None
    column = Series.mangaupdates_id if body.provider == "mangaupdates" else Series.anilist_id
    other = await session.scalar(select(Series).where(column == provider_id, Series.id != series_id))
    if other is not None:
        raise HTTPException(409, f"That entry is already in your library as {other.title!r}")
    lock = await acquire_series_lock(series_id)
    try:
        series = await session.scalar(
            select(Series).where(Series.id == series_id)
            .options(selectinload(Series.source_links), selectinload(Series.chapters))
        )
        if series is None:
            raise HTTPException(404, "Series not found")
        old = (f"MangaUpdates {series.mangaupdates_id}" if series.mangaupdates_id
               else f"AniList {series.anilist_id}")
        # fork (catalog): the entries this pick replaces, recorded as wrong for this series
        replaced_ids = {"mangaupdates": series.mangaupdates_id, "anilist": series.anilist_id}
        if body.provider == "mangaupdates":
            series.mangaupdates_id = provider_id
            # identity (title, cover, description) follows the chosen entry
            series.anilist_id = None
        else:
            series.anilist_id = provider_id
            # found again by title on the refresh, from the new AniList titles
            series.mangaupdates_id = None
        series.alt_titles = ""
        # picked by hand, so the match check takes it as right
        series.match_confirmed = f"{body.provider}:{provider_id}"
        # checked again for the new entry (it counts as confirmed by you)
        series.identity_state = ""
        removed_links = 0
        if body.relink_sources:
            for link in list(series.source_links):
                await session.delete(link)
                removed_links += 1
            for key in [k for k in task_module._link_retry_at if k[0] == series_id]:
                task_module._link_retry_at.pop(key, None)
        removed_chapters = 0
        if body.remove_missing_chapters:
            removed_chapters = await chapter_cleanup._remove_rows(
                session, series_id,
                [c.id for c in series.chapters if not (c.downloaded and c.file_path)],
            )
        session.add(HistoryEvent(
            series_id=series_id, event="rematched",
            detail=(f"{old} → {body.provider} {provider_id}; "
                    f"{removed_links} source link(s) and {removed_chapters} chapter(s) "
                    "without a file removed"),
        ))
        await session.commit()
        catalog_on = catalog_bridge.enabled(await settings_service.get_all(session))
        if catalog_on:
            catalog_bridge.identity_decision(series, body.provider, provider_id,
                                             replaced=replaced_ids, action="fix-match")
    finally:
        lock.release()
    log.info("Series %d rematched to %s %d", series_id, body.provider, provider_id)
    REFRESHING.add(series_id)
    asyncio.get_running_loop().create_task(refresh_series_full(series_id, force_scan=True))
    if body.provider == "mangaupdates":
        from ..catalog_identity import check_pending

        asyncio.get_running_loop().create_task(check_pending(force_ids=[series_id]))
    return {"status": "refreshing", "removed_links": removed_links,
            "removed_chapters": removed_chapters}


@router.post("/{series_id}/refresh", status_code=202)
async def refresh_series(
    series_id: int, wait: bool = False, session: AsyncSession = Depends(get_session)
):
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    if wait:
        # synchronous variant for flows that need the refreshed state next
        # (e.g. the volume-resync preview right after a refresh)
        await refresh_series_full(series_id)
        return {"status": "refreshed"}
    REFRESHING.add(series_id)
    asyncio.get_running_loop().create_task(refresh_series_full(series_id))
    return {"status": "refreshing"}


@router.put("/{series_id}/chapters/monitor", status_code=204)
async def monitor_chapters(
    series_id: int, body: ChapterMonitorIn, session: AsyncSession = Depends(get_session)
):
    result = await session.execute(
        select(Chapter).where(Chapter.series_id == series_id, Chapter.id.in_(body.chapter_ids))
    )
    for chapter in result.scalars().all():
        chapter.monitored = body.monitored
    await session.commit()


@router.put("/{series_id}/chapters/{chapter_id}/metadata", response_model=ChapterOut)
async def update_chapter_metadata(
    series_id: int,
    chapter_id: int,
    body: ChapterMetadataIn,
    session: AsyncSession = Depends(get_session),
):
    async with series_lock(series_id), manual_archive_lock:
        chapter = await session.get(Chapter, chapter_id)
        if chapter is None or chapter.series_id != series_id:
            raise HTTPException(404, "Chapter not found")
        # Only an actual edit changes provenance. Locking an unchanged value
        # keeps its source.
        title = body.title.strip()
        if title != chapter.title:
            chapter.title = title
            chapter.title_source = "manual" if title else ""
        if body.volume != chapter.volume:
            chapter.volume = body.volume
            chapter.volume_source = "manual" if body.volume is not None else ""
        chapter.title_locked = body.title_locked
        chapter.volume_locked = body.volume_locked
        if body.excluded is not None:
            chapter.excluded = body.excluded
        await session.commit()
        # Volume and exclusion feed the volume recommendations.
        await _refresh_issues(session, series_id)
        await session.refresh(chapter)
        return chapter


@router.get("/{series_id}/groups", response_model=list[SeriesGroupOut])
async def list_series_groups(series_id: int, session: AsyncSession = Depends(get_session)):
    """Scanlation groups the series' linked sources offer, with how many
    chapters each covers — the choices for preferred/blocked groups. Asks
    the sources live, so it is only fetched on demand."""
    result = await session.execute(
        select(Series).options(selectinload(Series.source_links)).where(Series.id == series_id)
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    values = await registry.apply_settings(session)
    links = {sl.source_name: sl for sl in series.source_links}
    sources = [src for src in registry.enabled_direct_sources(values) if src.name in links]

    async def groups_of(src) -> list[SeriesGroupOut]:
        chapters = await src.list_chapters(links[src.name].external_id)
        numbers: dict[str, set[float]] = {}
        for sc in chapters:
            if sc.group:
                numbers.setdefault(sc.group, set()).add(sc.number)
        return [
            SeriesGroupOut(source_name=src.name, group=group, chapters=len(covered))
            for group, covered in sorted(numbers.items(), key=lambda kv: -len(kv[1]))
        ]

    listings = await asyncio.gather(*(groups_of(src) for src in sources), return_exceptions=True)
    out: list[SeriesGroupOut] = []
    for listing in listings:
        if not isinstance(listing, BaseException):
            out.extend(listing)
    return out


@router.post("/{series_id}/volumes/merge", response_model=VolumeMergeOut)
async def merge_volumes_now(series_id: int, session: AsyncSession = Depends(get_session)):
    """Pack every closed, fully downloaded volume into one archive now,
    whether or not the series merges automatically."""
    from ..jobs.tasks import _load_series

    lock = await acquire_series_lock(series_id)
    try:
        series = await _load_series(session, series_id)
        if series is None:
            raise HTTPException(404, "Series not found")
        values = await settings_service.get_all(session)
        merged = await merge_complete_volumes(session, series, values, force=True)
    finally:
        lock.release()
    return VolumeMergeOut(merged=merged)


@router.get("/{series_id}/related", response_model=RelatedOut)
async def series_related(series_id: int, session: AsyncSession = Depends(get_session)):
    """Sequels, side stories and similar manga, each marked with the library
    series it already is (by provider id or any shared title)."""
    from ..related import related_titles

    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    try:
        related = await related_titles(series)
    except Exception as exc:
        raise HTTPException(502, f"Metadata providers unavailable: {exc}") from exc

    library = await LibraryIndex.load(session)

    def out(item) -> RelatedTitleOut:
        pid = int(item.provider_id)
        return RelatedTitleOut(
            provider=item.provider,
            provider_id=item.provider_id,
            title=item.title,
            alt_titles=item.alt_titles,
            cover_url=item.cover_url,
            year=item.year,
            status=item.status,
            format=item.format,
            relation=item.relation,
            in_library_series_id=library.find(
                pid if item.provider == "anilist" else None,
                pid if item.provider == "mangaupdates" else None,
                [item.title, *item.alt_titles],
            ),
        )

    return RelatedOut(
        relations=[out(r) for r in related.relations],
        recommendations=[out(r) for r in related.recommendations],
    )
