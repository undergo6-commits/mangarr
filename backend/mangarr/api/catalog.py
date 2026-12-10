"""Fork: Mangarr Catalog API (Settings -> Catalog, series page -> Chapter sources)."""

from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import catalog_bridge, settings_service
from ..catalog.queries import ROW_FILTERS
from ..catalog.review import ReviewError
from ..catalog.service import get_catalog
from ..db import get_session
from ..models import Chapter, Series

router = APIRouter(prefix="/catalog", tags=["catalog"])

_jobs: set[asyncio.Task] = set()


def _background(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)


@router.get("/status")
async def catalog_status(session: AsyncSession = Depends(get_session)):
    values = await settings_service.get_all(session)
    linked = (await session.execute(
        select(Series.id).where(Series.catalog_uuid.is_not(None)))).all()
    data = await get_catalog().status()
    data["backfill"] = await asyncio.to_thread(catalog_bridge.backfill_progress)
    return {"enabled": catalog_bridge.enabled(values), "linked_series": len(linked), **data}


@router.post("/mangabaka/download")
async def mangabaka_download():
    """Download tonight's dump from MangaBaka (runs in the background;
    poll /catalog/status for mangabaka_import)."""
    _background(get_catalog().import_mangabaka())
    await asyncio.sleep(0)
    return get_catalog().status_import()


@router.post("/mangabaka/import-file")
async def mangabaka_import_file():
    """Import the dump placed in <data>/catalog/staging/manual/."""
    _background(get_catalog().import_mangabaka_manual())
    await asyncio.sleep(0)
    return get_catalog().status_import()


@router.get("/mangabaka/inspect")
async def mangabaka_inspect():
    return await get_catalog().inspect_mangabaka()


@router.get("/mangabaka/lookup")
async def mangabaka_lookup(mangaupdates_id: int | None = None, title: str | None = None):
    """Check the local snapshot: by MangaUpdates ID and/or exact title."""
    reader = get_catalog().snapshot
    if not reader.available():
        raise HTTPException(404, "No MangaBaka snapshot imported")

    def run():
        out: dict = {}
        if mangaupdates_id:
            ids = reader.ids_for("mangaupdates", mangaupdates_id)
            out["by_mangaupdates"] = [
                {"id": i, "title": (reader.record(i, follow_merges=False) or {}).get("title")} for i in ids]
        if title:
            out["by_title"] = reader.search_title(title)
        return out

    return await asyncio.to_thread(run)


@router.post("/series/{series_id}/collect")
async def collect_series(series_id: int, session: AsyncSession = Depends(get_session)):
    """Ask every linked source for its chapter list now and record it.
    Catalog only: chapters, files and downloads are untouched."""
    values = await settings_service.get_all(session)
    if not catalog_bridge.enabled(values):
        raise HTTPException(409, "Turn the catalog on first (Settings -> Catalog)")
    try:
        return await catalog_bridge.collect_series(series_id)
    except LookupError:
        raise HTTPException(404, "Series not found") from None


@router.get("/series/{series_id}/chapters")
async def series_chapters(
    series_id: int,
    filter: str = Query("all"),
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),
):
    """Chapter rows x source columns, plus each row's Mangarr chapter matched
    by number. That match is only a guess until mappings are confirmed
    (Batch 2), and a number two labels share ("1.1" and "1.10") is flagged."""
    if filter not in ROW_FILTERS:
        raise HTTPException(422, f"filter must be one of {', '.join(ROW_FILTERS)}")
    values = await settings_service.get_all(session)
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    base = {"enabled": catalog_bridge.enabled(values), "series_id": series_id}
    if not series.catalog_uuid:
        return {**base, "linked": False}
    matrix = await get_catalog().matrix(series.catalog_uuid, row_filter=filter,
                                        offset=offset, limit=limit)
    if matrix is None:
        return {**base, "linked": False}

    chapters = (await session.scalars(
        select(Chapter).where(Chapter.series_id == series_id))).all()
    by_number = {c.number: c for c in chapters}
    numbers_seen: dict[float, int] = {}
    for row in matrix["rows"]:
        number = _as_float(row["label"])
        if number is not None:
            numbers_seen[number] = numbers_seen.get(number, 0) + 1
    for row in matrix["rows"]:
        number = _as_float(row["label"])
        chapter = by_number.get(number) if number is not None else None
        row["mangarr"] = None if chapter is None else {
            "id": chapter.id,
            "number": chapter.number,
            "downloaded": chapter.downloaded,
            "monitored": chapter.monitored,
            "excluded": chapter.excluded,
            "match": "ambiguous" if numbers_seen.get(number, 0) > 1 else "number",
        }
    return {**base, "linked": True, **matrix}


def _as_float(label: str) -> float | None:
    try:
        return float(Decimal(label))
    except (InvalidOperation, ValueError):
        return None


# ------------------------------------------------------------------ review

class PatternDecision(BaseModel):
    key: str
    accept: bool
    expected_count: int | None = None


class Target(BaseModel):
    label: str
    part: int | None = None
    relation: str | None = None


class ReleaseDecision(BaseModel):
    action: str  # map | reject | clear
    targets: list[Target] = []
    reason: str = ""


async def _linked_series(session: AsyncSession, series_id: int) -> tuple[Series, str]:
    values = await settings_service.get_all(session)
    if not catalog_bridge.enabled(values):
        raise HTTPException(409, "Turn the catalog on first (Settings -> Catalog)")
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    if not series.catalog_uuid:
        raise HTTPException(409, "Nothing recorded for this series yet: collect it first")
    return series, series.catalog_uuid


@router.get("/series/{series_id}/review")
async def series_review(series_id: int, session: AsyncSession = Depends(get_session)):
    """Open proposals grouped by source and pattern, and recent decisions."""
    series, series_uuid = await _linked_series(session, series_id)
    catalog = get_catalog()
    return {"items": await catalog.attention(series_uuid, await _owned(session, series)),
            "history": await catalog.history(series_uuid)}


async def _owned(session: AsyncSession, series: Series) -> set[str]:
    from ..models import Chapter

    numbers = (await session.scalars(select(Chapter.number).where(
        Chapter.series_id == series.id, Chapter.downloaded.is_(True)))).all()
    from ..catalog.labels import label_from_number

    return {label for n in numbers if (label := label_from_number(n))}


class DeferIn(BaseModel):
    key: str
    deferred: bool = True


@router.post("/series/{series_id}/defer")
async def defer_question(series_id: int, body: DeferIn, session: AsyncSession = Depends(get_session)):
    """"Not sure — decide later": the question stays, put off, and stops
    blocking readiness. Nothing is decided."""
    _, series_uuid = await _linked_series(session, series_id)
    return await get_catalog().set_deferred(series_uuid, body.key, body.deferred)


# ----------------------------------------------------- library (Batch 3)

@router.get("/overview")
async def library_overview(summary: bool = False):
    """Readiness of every linked series, worked out in the background; the
    last result is returned while a new one is computed. ``summary``: totals
    only (for badges and banners)."""
    if _overview_stale():
        catalog_bridge.start_overview()
    data = catalog_bridge.overview()
    if summary:
        data.pop("series")
    return data


def _overview_stale() -> bool:
    """Never checked, or showing the overview saved before a restart (fork:
    then only series that changed since are recalculated)."""
    data = catalog_bridge.overview()
    return (data["computed_at"] is None or data["from_disk"]) and not data["computing"]


@router.get("/shadow")
async def automatic_checking_trial():
    """Automatic verification in shadow mode: what the rules would confirm
    and how that compares with your own decisions. Changes nothing."""
    return await get_catalog().shadow_report()


@router.post("/overview/refresh")
async def refresh_library_overview(full: bool = False):
    """Recount the library: series that changed, or every series (``full``)."""
    catalog_bridge.start_overview(full)
    return catalog_bridge.overview()


@router.post("/overview/series/{series_id}")
async def refresh_overview_row(series_id: int):
    """Recompute one series' row (after answering one of its questions)."""
    row = await catalog_bridge.refresh_row(series_id)
    if row is None:
        raise HTTPException(404, "Series not in the catalog")
    return row


class BulkIn(BaseModel):
    kind: str  # agree | split | control | leftovers
    # agree / split: [{"series_id": 1, "expected": 80}]; control / leftovers: [1, 2, 3]
    items: list


@router.get("/bulk")
async def bulk_progress():
    return catalog_bridge.job_progress()


@router.post("/bulk")
async def start_bulk(body: BulkIn):
    """Apply one action to the series you picked in its preview. agree:
    accept where all sites agree (only if unchanged since the preview);
    control: let the catalog decide (fully ready series only); leftovers:
    stop wanting chapter rows the catalog doesn't expect."""
    if catalog_bridge.job_progress()["running"]:
        raise HTTPException(409, "Another bulk action is still running")
    if not body.items:
        raise HTTPException(422, "Pick at least one series")
    try:
        if body.kind in ("agree", "split"):
            items = [{"series_id": int(i["series_id"]), "expected": int(i["expected"])} for i in body.items]
        else:
            items = [int(i) for i in body.items]
        return catalog_bridge.start_job(body.kind, items)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(422, f"Bad request: {exc}") from None


@router.get("/auto")
async def auto_confirmed(session: AsyncSession = Depends(get_session)):
    """Series with automatic confirmations (step 5), newest first."""
    from ..catalog.verify import auto_confirmed as listing

    rows = await asyncio.to_thread(listing, get_catalog().store)
    ids = dict((await session.execute(select(Series.catalog_uuid, Series.id).where(
        Series.catalog_uuid.in_([r["series_uuid"] for r in rows])))).all()) if rows else {}
    return [{**r, "series_id": ids.get(r["series_uuid"])} for r in rows]


@router.post("/series/{series_id}/auto/leave-out")
async def auto_leave_out(series_id: int, session: AsyncSession = Depends(get_session)):
    """Undo this series' automatic confirmations and stop making them there."""
    from ..catalog.verify import leave_out

    _, series_uuid = await _linked_series(session, series_id)
    return {"undone": await asyncio.to_thread(leave_out, get_catalog().store, series_uuid)}


class FileCheckIn(BaseModel):
    scope: str = "managed"  # managed | linked
    recheck: bool = False   # also files already checked with an answer


@router.get("/files")
async def file_report():
    """Library-wide file check: counts, and files whose evidence disagrees."""
    return await catalog_bridge.file_report()


@router.post("/files/check")
async def start_file_check(body: FileCheckIn, session: AsyncSession = Depends(get_session)):
    """Check linked chapter files against the catalog, in the background
    (progress under /bulk). Only records results: no file or download changes."""
    if catalog_bridge.job_progress()["running"]:
        raise HTTPException(409, "Another bulk action is still running")
    query = select(Series.id).where(Series.catalog_uuid.is_not(None), Series.deletion_pending.is_(False))
    if body.scope == "managed":
        query = query.where(Series.catalog_controlled.is_(True))
    elif body.scope != "linked":
        raise HTTPException(422, "scope must be managed or linked")
    ids = [r[0] for r in (await session.execute(query.order_by(Series.title))).all()]
    if not ids:
        raise HTTPException(422, "No series to check")
    return catalog_bridge.start_job("files", [{"series_id": i, "recheck": body.recheck} for i in ids])


@router.post("/series/{series_id}/files/check")
async def check_one_series_files(series_id: int):
    """Check one series' files again now (all of them)."""
    try:
        return await catalog_bridge.check_series_files(series_id, recheck=True)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


# ---- step 6.2: fix files that don't match (see file_fixes.py)

@router.get("/files/fixes/preview")
async def file_fixes_preview(series_id: int | None = None):
    """What fixing would do, for one series or every series with such files.
    Read-only."""
    from .. import file_fixes

    if series_id is None:
        return await file_fixes.preview_all()
    try:
        return await file_fixes.preview_series(series_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


class FixFilesIn(BaseModel):
    series_ids: list[int]


@router.post("/files/fixes")
async def file_fixes_apply_all(body: FixFilesIn):
    """Fix the listed series in the background (progress under /bulk). Each
    series is planned again just before its files move."""
    if catalog_bridge.job_progress()["running"]:
        raise HTTPException(409, "Another bulk action is still running")
    if not body.series_ids:
        raise HTTPException(422, "No series to fix")
    return catalog_bridge.start_job("fixfiles", [int(i) for i in body.series_ids])


@router.post("/series/{series_id}/files/fix")
async def file_fixes_apply(series_id: int):
    """Fix one series' files now."""
    from .. import file_fixes

    if catalog_bridge.job_progress()["running"]:
        raise HTTPException(409, "A bulk action is still running")
    try:
        return await file_fixes.apply_series(series_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/files/fixes")
async def file_fixes_recent():
    """Applied fixes, newest first, with whether they were undone."""
    from .. import file_fixes

    return await asyncio.to_thread(file_fixes.recent)


@router.post("/files/fixes/{fix_id}/undo")
async def file_fixes_undo(fix_id: str):
    from .. import file_fixes

    try:
        return await file_fixes.undo(fix_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/series/{series_id}/review")
async def decide_series_pattern(series_id: int, body: PatternDecision,
                                session: AsyncSession = Depends(get_session)):
    """Accept or reject every open proposal of one pattern at once."""
    _, series_uuid = await _linked_series(session, series_id)
    try:
        return await get_catalog().decide_pattern(series_uuid, body.key, body.accept, body.expected_count)
    except ReviewError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/series/{series_id}/releases/{release_id}")
async def decide_release(series_id: int, release_id: int, body: ReleaseDecision,
                         session: AsyncSession = Depends(get_session)):
    """Map one release to chapter(s), reject it, or clear your decision."""
    _, series_uuid = await _linked_series(session, series_id)
    catalog = get_catalog()

    def owner():
        owning = catalog.series_of_release(release_id)
        with catalog.store.read() as conn:
            return owning, catalog.store.resolve_uuid(conn, series_uuid)

    owning, resolved = await asyncio.to_thread(owner)
    if owning is None or owning != resolved:
        raise HTTPException(404, "That release isn't part of this series")
    try:
        if body.action == "map":
            return await catalog.map_release(release_id, [t.model_dump() for t in body.targets], body.reason)
        if body.action == "reject":
            return await catalog.reject_release(release_id, body.reason)
        if body.action == "clear":
            return await catalog.clear_release(release_id)
    except ReviewError as exc:
        raise HTTPException(422, str(exc)) from None
    raise HTTPException(422, "action must be map, reject or clear")


# ---------------------------------------------------------------- backfill

class BackfillStart(BaseModel):
    scope: str = "missing"  # missing | all | resume | retry


@router.get("/backfill")
async def backfill_status():
    return await asyncio.to_thread(catalog_bridge.backfill_progress)


@router.post("/backfill")
async def backfill_start(body: BackfillStart, session: AsyncSession = Depends(get_session)):
    """Collect every library series with linked sources, one series at a
    time (resumable; each source keeps its own rate limits)."""
    if body.scope not in ("missing", "all", "resume", "retry"):
        raise HTTPException(422, "scope must be missing, all, resume or retry")
    if not catalog_bridge.enabled(await settings_service.get_all(session)):
        raise HTTPException(409, "Turn the catalog on first (Settings -> Catalog)")
    return await catalog_bridge.start_backfill(body.scope)


@router.delete("/backfill")
async def backfill_cancel():
    return catalog_bridge.cancel_backfill()


# --------------------------------------------------------------- downloads

class ControlIn(BaseModel):
    enabled: bool
    # switch on even though the series isn't fully ready (after the warning)
    confirm: bool = False


async def _readiness(session: AsyncSession, series: Series) -> dict:
    from sqlalchemy.orm import selectinload

    try:
        data = await get_catalog().readiness(series.catalog_uuid, await _owned(session, series))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"Catalog unavailable: {type(exc).__name__}: {exc}") from None
    loaded = await session.scalar(
        select(Series).where(Series.id == series.id).options(selectinload(Series.chapters)))
    catalog_bridge.apply_root_check(data, loaded.root_folder_id is not None)
    data["files"] = catalog_bridge.file_links(loaded)
    data["controlled"] = bool(series.catalog_controlled)
    progress = catalog_bridge.backfill_progress()
    data["checking"] = progress.get("running") and progress.get("current") == str(series.id)
    return data


@router.get("/series/{series_id}/readiness")
async def series_readiness(series_id: int, session: AsyncSession = Depends(get_session)):
    """Whether the catalog understands this series well enough to manage its
    downloads, with plain-language reasons. Not the same as complete."""
    series, _ = await _linked_series(session, series_id)
    return await _readiness(session, series)


@router.get("/series/{series_id}/plan")
async def series_plan(series_id: int, session: AsyncSession = Depends(get_session)):
    """What a catalog-controlled series would download: chapters with a
    confirmed whole release, chapters held (only parts confirmed), and how
    many have nothing confirmed yet."""
    series, _ = await _linked_series(session, series_id)
    try:
        plan = await catalog_bridge.load_plan(series)
    except catalog_bridge.CatalogUnavailable as exc:
        raise HTTPException(503, f"Catalog unavailable: {exc}") from None
    chapters = list(plan.chapters.values()) if plan else []
    return {
        "controlled": series.catalog_controlled,
        "confirmed_chapters": len(chapters),
        "downloadable": [c.label for c in chapters if c.releases],
        "held": [{"label": c.label, "reason": c.held} for c in chapters if c.held],
        "sources": sorted({r.provider for c in chapters for r in c.releases}),
    }


@router.post("/series/{series_id}/control")
async def series_control(series_id: int, body: ControlIn, session: AsyncSession = Depends(get_session)):
    """Turn catalog-controlled downloads on or off for one series. On: the
    series' expected chapters and downloads follow your confirmed mappings
    only (rows are added or linked, never removed or renumbered). Off: the
    legacy rules apply again; links stay for next time."""
    from sqlalchemy.orm import selectinload

    from ..automation import chapter_is_wanted
    from ..jobs.tasks import acquire_series_lock
    from ..models import HistoryEvent

    series, _ = await _linked_series(session, series_id)
    if not body.enabled:
        series.catalog_controlled = False
        session.add(HistoryEvent(series_id=series_id, event="catalog_control", detail="off"))
        await session.commit()
        return {"controlled": False}
    try:
        plan = await catalog_bridge.load_plan(series)
    except catalog_bridge.CatalogUnavailable as exc:
        raise HTTPException(503, f"Catalog unavailable: {exc}") from None
    if plan is None or not any(c.releases for c in plan.chapters.values()):
        raise HTTPException(409, "Confirm some mappings first (accept suggestions in Chapter sources)")
    ready = await _readiness(session, series)
    if not (ready["state"] == "ready" and ready["held_parts"] == 0) and not body.confirm:
        # one series may still be switched on, after a plain warning; bulk
        # switching (Catalog page) only ever picks fully ready series
        raise HTTPException(409, {
            "needs_confirm": True,
            "message": "This series isn't fully ready. Chapters that aren't confirmed won't download "
                       "until you answer the open questions.",
            "reasons": ready["reasons"],
        })
    lock = await acquire_series_lock(series_id)
    try:
        series = await session.scalar(
            select(Series).where(Series.id == series_id).options(selectinload(Series.chapters)))
        synced = catalog_bridge.sync_controlled(series, plan, chapter_is_wanted)
        series.catalog_controlled = True
        session.add(HistoryEvent(
            series_id=series_id, event="catalog_control",
            detail=(f"on{' (not fully ready, confirmed)' if body.confirm else ''}: "
                    f"{synced['created']} chapter(s) added, {synced['linked']} linked"
                    + (f"; not represented: {'; '.join(synced['collisions'])}" if synced["collisions"] else "")
                    + (f"; conflicts: {'; '.join(synced['conflicts'])}" if synced["conflicts"] else ""))[:1000],
        ))
        await session.commit()
    finally:
        lock.release()
    return {"controlled": True, **synced}
