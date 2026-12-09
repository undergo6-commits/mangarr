"""Operational side of the catalog link (the catalog itself never imports this).

Turns what a chapter refresh already fetched into catalog observations,
records them in the background, then writes the series' link column. Order:
catalog first (idempotent), link second, so a failed link write is simply
done again next time. Nothing here may slow down or break the refresh.
"""

from __future__ import annotations

import asyncio
import logging

from .catalog.observations import CACHED, COMPLETE, FAILED, ProviderObs, ReleaseObs, SeriesRef

log = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()
# one recording per series at a time; a newer refresh waits its turn
_locks: dict[int, asyncio.Lock] = {}


def enabled(values: dict[str, str]) -> bool:
    return values.get("catalog_enabled", "false") == "true"


def series_ref(series) -> SeriesRef:
    alt = [t.strip() for t in (getattr(series, "alt_titles", "") or "").splitlines() if t.strip()]
    return SeriesRef(
        local_id=series.id,
        catalog_uuid=getattr(series, "catalog_uuid", None) or None,
        title=series.title or "",
        alt_titles=alt[:50],
        mangaupdates_id=getattr(series, "mangaupdates_id", None),
        anilist_id=getattr(series, "anilist_id", None),
        mangabaka_id=getattr(series, "mangabaka_id", None),
    )


def provider_obs(source_name: str, link, chapters, exc, *, cached: bool,
                 display_name: str = "", raw=None) -> ProviderObs | None:
    """One source's answer as an observation; None when it wasn't asked.
    ``raw`` is the source's unfiltered list (every group's copy): it only
    tells the catalog which releases still exist."""
    from .jobs.tasks import SourceCoolingDown

    if isinstance(exc, SourceCoolingDown):
        return None
    base = dict(provider_key=source_name, external_series_id=str(link.external_id),
                display_name=display_name, title=link.external_title or "",
                url=link.external_url or "")
    if exc is not None:
        return ProviderObs(outcome=FAILED, error=f"{type(exc).__name__}: {exc}"[:500], **base)
    releases = [
        ReleaseObs(
            external_release_id=str(c.external_id),
            parsed_number=c.number,
            raw_label=getattr(c, "raw_label", None),
            raw_name=getattr(c, "raw_name", None),
            title=c.title or "",
            volume_label=str(c.volume) if c.volume is not None else None,
            provider_order=getattr(c, "provider_order", None),
            language=c.language or "",
            group_name=c.group or "",
            url=c.url or "",
        )
        for c in chapters or []
    ]
    present = frozenset(str(c.external_id) for c in raw) if raw is not None else None
    return ProviderObs(outcome=CACHED if cached else COMPLETE, releases=releases,
                       present_ids=present, **base)


def schedule(series_id: int, ref: SeriesRef, observations: list[ProviderObs],
             linked: list[tuple[str, str]] | None = None) -> None:
    """Record in the background; the refresh never waits for the catalog."""
    if not observations:
        return
    _spawn(_record(series_id, ref, observations, linked))


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _write_link(series_id: int, series_uuid: str, current: str | None) -> None:
    """Second step of every catalog write: point the series at its catalog
    record. Safe to repeat; a failure is retried on the next write."""
    if series_uuid == current:
        return
    from sqlalchemy import update

    from .db import session_scope
    from .models import Series

    async with session_scope() as session:
        await session.execute(update(Series).where(Series.id == series_id).values(catalog_uuid=series_uuid))
        await session.commit()


async def _record(series_id: int, ref: SeriesRef, observations: list[ProviderObs],
                  linked: list[tuple[str, str]] | None = None) -> str | None:
    from .catalog.service import get_catalog

    lock = _locks.setdefault(series_id, asyncio.Lock())
    try:
        async with lock:
            series_uuid = await get_catalog().record_refresh_linked(ref, observations, linked)
            await _write_link(series_id, series_uuid, ref.catalog_uuid)
            return series_uuid
    except Exception:  # noqa: BLE001 — the catalog must never break refreshes
        log.warning("catalog: recording a refresh failed for series %s", series_id, exc_info=True)
        return None


def linked_entries(series) -> list[tuple[str, str]]:
    return [(sl.source_name, str(sl.external_id)) for sl in series.source_links]


async def drain() -> None:
    """Wait for background recordings (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


# ----------------------------------------------------------------- identity

def identity_decision(series, namespace: str, value, *, replaced: dict | None = None,
                      action: str = "fix-match") -> None:
    """A hand-picked (Fix Match) or hand-confirmed entry becomes a manual
    catalog fact, in the background. Only factual identity: display titles,
    folders and download preferences are never sent."""
    if value in (None, ""):
        return
    _spawn(_identity(series.id, series_ref(series), namespace, str(value), replaced or {}, action))


async def _identity(series_id: int, ref: SeriesRef, namespace: str, value: str,
                    replaced: dict, action: str) -> None:
    from .catalog.service import get_catalog

    lock = _locks.setdefault(series_id, asyncio.Lock())
    try:
        async with lock:
            series_uuid = await get_catalog().record_identity(
                ref, namespace, value, replaced=replaced, action=action)
            await _write_link(series_id, series_uuid, ref.catalog_uuid)
    except Exception:  # noqa: BLE001
        log.warning("catalog: recording the identity decision failed for series %s", series_id,
                    exc_info=True)


# ------------------------------------------------------------- collecting

async def collect_series(series_id: int) -> dict:
    """Ask every linked, enabled source for its chapter list now and record
    the answers (catalog only: chapters, files and downloads are untouched)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from .catalog.readiness import COMPLETE as C_COMPLETE, FAILED as C_FAILED, PARTIAL as C_PARTIAL
    from .catalog.service import get_catalog
    from .db import session_scope
    from .jobs.tasks import _bounded, _list_chapters_cached
    from .models import Series
    from .sources import registry

    async with session_scope() as session:
        values = await registry.apply_settings(session)
        series = await session.scalar(
            select(Series).where(Series.id == series_id)
            .options(selectinload(Series.source_links))
        )
        if series is None:
            raise LookupError("series not found")
        links = {sl.source_name: sl for sl in series.source_links}
        linked = linked_entries(series)
        sources = [src for src in registry.enabled_direct_sources(values) if src.name in links]
        ref = series_ref(series)
        title = series.title
    # network outside any database session
    raw_lists: dict = {}
    results = await asyncio.gather(*(
        _bounded(src.name, _list_chapters_cached(src, links[src.name].external_id, None, series,
                                                 raw_lists), title)
        for src in sources
    ))
    observations = [
        obs for name, chapters, exc in results
        if (obs := provider_obs(name, links[name], chapters, exc, cached=False,
                                display_name=registry.display_name(name),
                                raw=raw_lists.get(name) if exc is None else None)) is not None
    ]
    # complete only when every linked, enabled source answered
    answered = {o.provider_key for o in observations if o.outcome != FAILED}
    problems = [f"{name}: {type(exc).__name__}: {exc}"[:200] for name, _, exc in results if exc is not None]
    total, ok = len(sources), len(answered)
    outcome = (C_COMPLETE if total and ok == total else C_FAILED if ok == 0 else C_PARTIAL)
    if not total:
        problems.append("no enabled source is linked")
    lock = _locks.setdefault(series_id, asyncio.Lock())
    async with lock:
        series_uuid = await get_catalog().record_refresh_linked(ref, observations, linked)
        await _write_link(series_id, series_uuid, ref.catalog_uuid)
        await get_catalog().record_collection(series_uuid, outcome, total, ok, "; ".join(problems))
    return {
        "series_uuid": series_uuid,
        "outcome": outcome,
        "sources": [{"source": o.provider_key, "name": o.display_name or o.provider_key,
                     "outcome": o.outcome, "releases": len(o.releases), "error": o.error}
                    for o in observations],
    }


# --------------------------------------------------------------- backfill

BACKFILL_KEY = "backfill_queue"
BACKFILL_FAILED_KEY = "backfill_failed"  # series whose collection failed or was partial
BACKFILL_PAUSE = 2.0  # seconds between series, on top of each source's own limits
_backfill: dict = {"running": False, "done": 0, "total": 0, "failed": 0, "current": "", "error": "",
                   "cancel": False}


def backfill_progress() -> dict:
    out = {k: v for k, v in _backfill.items() if k != "cancel"}
    try:
        out["remaining_saved"] = len(_saved_queue())
        out["failed_saved"] = len(_saved_queue(BACKFILL_FAILED_KEY))
    except Exception:  # noqa: BLE001
        out["remaining_saved"] = 0
        out["failed_saved"] = 0
    return out


def _saved_queue(key: str = BACKFILL_KEY) -> list[int]:
    import json

    from .catalog.service import get_catalog

    store = get_catalog().store
    with store.read() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else []


def _save_queue(queue: list[int], key: str = BACKFILL_KEY) -> None:
    import json

    from .catalog.service import get_catalog

    with get_catalog().store.write() as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET"
                     " value=excluded.value", (key, json.dumps(queue)))


def _note_failed(series_id: int, failed: bool) -> None:
    """Keep the saved list of series to retry up to date (durable)."""
    current = _saved_queue(BACKFILL_FAILED_KEY)
    if failed and series_id not in current:
        _save_queue(current + [series_id], BACKFILL_FAILED_KEY)
    elif not failed and series_id in current:
        _save_queue([s for s in current if s != series_id], BACKFILL_FAILED_KEY)


async def start_backfill(scope: str = "missing") -> dict:
    """Collect every library series with linked sources, one at a time.
    scope: "missing" (no complete collection yet: being linked by a normal
    refresh doesn't count), "all", "resume" (the saved queue of an
    interrupted run) or "retry" (series whose last collection failed or was
    partial). The queue is saved after each series, so a restart resumes
    where it stopped; failures are saved separately for "retry"."""
    from sqlalchemy import select

    from .catalog.service import get_catalog
    from .db import session_scope
    from .models import Series, SeriesSourceLink

    if _backfill["running"]:
        return backfill_progress()
    if scope == "resume":
        queue = await asyncio.to_thread(_saved_queue)
    elif scope == "retry":
        queue = await asyncio.to_thread(_saved_queue, BACKFILL_FAILED_KEY)
        await asyncio.to_thread(_save_queue, queue)
    else:
        async with session_scope() as session:
            stmt = (select(Series.id, Series.catalog_uuid).where(Series.deletion_pending.is_(False))
                    .where(Series.id.in_(select(SeriesSourceLink.series_id))).order_by(Series.id))
            rows = (await session.execute(stmt)).all()
        if scope == "missing":
            done = await get_catalog().collected_complete()
            queue = [sid for sid, uuid in rows if not uuid or uuid not in done]
        else:
            queue = [sid for sid, _ in rows]
        await asyncio.to_thread(_save_queue, queue)
    _backfill.update(running=True, done=0, total=len(queue), failed=0, current="", error="", cancel=False)
    _spawn(_run_backfill(queue))
    return backfill_progress()


def cancel_backfill() -> dict:
    _backfill["cancel"] = True
    return backfill_progress()


async def _run_backfill(queue: list[int]) -> None:
    try:
        while queue and not _backfill["cancel"]:
            series_id = queue[0]
            _backfill["current"] = str(series_id)
            failed = False
            try:
                result = await collect_series(series_id)
                failed = result.get("outcome") != "complete"
            except LookupError:
                pass  # deleted meanwhile
            except Exception as exc:  # noqa: BLE001 — one series never stops the run
                failed = True
                log.warning("catalog backfill: series %s failed: %s", series_id, exc)
            if failed:
                _backfill["failed"] += 1
            # saved before the queue moves on, so a crash can't lose a failure
            await asyncio.to_thread(_note_failed, series_id, failed)
            queue.pop(0)
            _backfill["done"] += 1
            await asyncio.to_thread(_save_queue, queue)
            await asyncio.sleep(BACKFILL_PAUSE)
    except Exception as exc:  # noqa: BLE001
        _backfill["error"] = f"{type(exc).__name__}: {exc}"
        log.exception("catalog backfill stopped")
    finally:
        _backfill.update(running=False, current="")


# ------------------------------------------------------- downloads (Batch 2)
#
# A series with catalog_controlled on takes its expected chapters and the
# releases it downloads from your confirmed mappings only. Every other series
# keeps the legacy rules; with the catalog on, a grab that disagrees with a
# catalog proposal is noted in the series history (warning only).

CATALOG_HOLD = "held by the catalog"
# chapters.catalog_link: how a row got its catalog chapter. "" on rows linked
# before Batch 2.5 means the same as "number".
LINK_NUMBER, LINK_CREATED, LINK_VERIFIED = "number", "created", "verified"


def file_links(series) -> dict:
    """Chapter files whose link to the catalog rests on the number alone."""
    linked = [c for c in series.chapters if c.canonical_uuid]
    by_number = [c for c in linked if c.downloaded and (c.catalog_link or LINK_NUMBER) == LINK_NUMBER]
    return {
        "linked": len(linked),
        "files_by_number": len(by_number),
        "files_verified": sum(1 for c in linked if c.downloaded and c.catalog_link == LINK_VERIFIED),
    }


class CatalogUnavailable(RuntimeError):
    """The catalog couldn't be read: catalog-controlled series wait rather
    than fall back to the legacy numbering."""


def controlled(series) -> bool:
    return bool(getattr(series, "catalog_controlled", False))


def label_number(label: str) -> float | None:
    from decimal import Decimal, InvalidOperation

    try:
        return float(Decimal(label))
    except (InvalidOperation, ValueError):
        return None


async def load_plan(series):
    """The series' download plan, or None when it isn't in the catalog.
    Raises CatalogUnavailable when the catalog can't be read."""
    from .catalog.acquisition import build_plan
    from .catalog.service import get_catalog

    if not getattr(series, "catalog_uuid", None):
        return None
    try:
        return await asyncio.to_thread(build_plan, get_catalog().store, series.catalog_uuid)
    except Exception as exc:  # noqa: BLE001
        raise CatalogUnavailable(f"{type(exc).__name__}: {exc}") from None


def sync_controlled(series, plan, wanted) -> dict:
    """Make the series' chapter rows match the plan: link existing rows by
    number, create rows the plan expects. Never deletes, renumbers or
    touches files; excluded tombstones stay excluded. Labels that can't be
    held by the numeric chapter column (1.1 vs 1.10) are reported, not forced.
    ``wanted(series, number)`` decides monitoring for new rows. Caller commits."""
    from .models import Chapter

    by_number = {c.number: c for c in series.chapters}
    by_uuid = {c.canonical_uuid: c for c in series.chapters if c.canonical_uuid}
    taken: dict[float, str] = {}
    out = {"created": 0, "linked": 0, "collisions": [], "conflicts": [], "held": []}
    for label, planned in plan.chapters.items():
        if planned.held:
            out["held"].append(label)
        if planned.kind == "non_story":
            continue
        if planned.uuid in by_uuid:
            taken[by_uuid[planned.uuid].number] = label
            continue
        number = label_number(label)
        if number is None:
            out["collisions"].append(f"{label}: not a number the chapter list can hold")
            continue
        if number in taken:
            out["collisions"].append(f"{label} and {taken[number]} are both chapter {number:g} in Mangarr")
            continue
        taken[number] = label
        chapter = by_number.get(number)
        if chapter is None:
            if planned.extra and planned.held:
                continue  # held extras get no row until you want extras
            chapter = Chapter(number=number, monitored=wanted(series, number), canonical_uuid=planned.uuid,
                              catalog_link=LINK_CREATED)
            series.chapters.append(chapter)
            by_number[number] = chapter
            out["created"] += 1
        elif chapter.canonical_uuid and chapter.canonical_uuid != planned.uuid:
            out["conflicts"].append(f"chapter {number:g} is linked to another catalog chapter")
        else:
            chapter.canonical_uuid = planned.uuid
            # by number only: nothing has checked that its file is this chapter
            chapter.catalog_link = LINK_NUMBER
            out["linked"] += 1
        by_uuid[planned.uuid] = chapter
    return out


def release_chapters(series, plan) -> dict[tuple[str, str], object]:
    """(source, release id) -> the Mangarr chapter that release is."""
    by_uuid = {c.canonical_uuid: c for c in series.chapters if c.canonical_uuid}
    out = {}
    for key, label in plan.release_label.items():
        chapter = by_uuid.get(plan.chapters[label].uuid)
        if chapter is not None:
            out[key] = chapter
    return out


def disagreement(plan, source: str, release_id: str, number: float) -> list[str]:
    """Catalog labels for a release when none of them is ``number``."""
    if plan is None:
        return []
    labels = plan.any_labels.get((source, str(release_id))) or set()
    if not labels or any(label_number(l) == number for l in labels):
        return []
    return sorted(labels)


async def install_problem(series, chapter, source: str, release_id: str) -> str | None:
    """Why a download for a catalog-controlled series must not be installed
    (its mapping changed or isn't confirmed any more), or None."""
    if not controlled(series):
        return None
    try:
        plan = await load_plan(series)
    except CatalogUnavailable as exc:
        return f"{CATALOG_HOLD}: catalog unavailable ({exc})"
    if plan is None:
        return f"{CATALOG_HOLD}: the series isn't in the catalog"
    label = plan.release_label.get((source, str(release_id)))
    if label is None:
        return f"{CATALOG_HOLD}: this release is no longer confirmed for any chapter; review it in Chapter sources"
    if chapter.canonical_uuid != plan.chapters[label].uuid:
        return f"{CATALOG_HOLD}: the catalog now maps this release to chapter {label}; review it in Chapter sources"
    return None
