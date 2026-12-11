"""Operational side of the catalog link (the catalog itself never imports this).

Turns what a chapter refresh already fetched into catalog observations,
records them in the background, then writes the series' link column. Order:
catalog first (idempotent), link second, so a failed link write is simply
done again next time. Nothing here may slow down or break the refresh.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial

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

def _empty_listing(exc: BaseException) -> bool:
    """A source saying it has no chapters for the series (not an error)."""
    return "no chapters found" in str(exc).lower()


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
    # complete only when every linked, enabled source answered. "No chapters
    # found" is an answer (the site has the series but no chapters), so it
    # doesn't make the collection partial; its observation stays a failure,
    # so nothing already matched is dropped on what may be a site hiccup.
    answered = {o.provider_key for o in observations if o.outcome != FAILED}
    answered |= {name for name, _, exc in results if exc is not None and _empty_listing(exc)}
    problems = [f"{name}: {type(exc).__name__}: {exc}"[:200] for name, _, exc in results
                if exc is not None and not _empty_listing(exc)]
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
    files = [c for c in linked if c.downloaded]
    verified = [c for c in files if file_verified(c)]
    flagged = [c for c in files if file_flag(c)]
    return {
        "linked": len(linked),
        "files_by_number": len(files) - len(verified),
        "files_verified": len(verified),
        "files_flagged": len(flagged),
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


EXTRAS_KEY = "catalog_extras"
_extras_cache: dict = {"value": False, "at": None}


async def extras_wanted() -> bool:
    """Settings -> Catalog -> download extras (bonus chapters, omakes,
    specials). Read at most every 30 s; off until you choose."""
    import time

    now = time.monotonic()
    if _extras_cache["at"] is not None and now - _extras_cache["at"] < 30:
        return _extras_cache["value"]
    from sqlalchemy import select

    from .db import session_scope
    from .models import Setting

    try:
        async with session_scope() as session:
            value = await session.scalar(select(Setting.value).where(Setting.key == EXTRAS_KEY))
    except Exception:  # noqa: BLE001 - keep the last known answer
        return _extras_cache["value"]
    _extras_cache.update(value=(value == "true"), at=now)
    return _extras_cache["value"]


def forget_extras_setting() -> None:
    _extras_cache["at"] = None


async def load_plan(series, *, extras: bool | None = None):
    """The series' download plan, or None when it isn't in the catalog.
    Raises CatalogUnavailable when the catalog can't be read. Extras are
    held unless you chose to download them (``extras`` overrides)."""
    from .catalog.acquisition import build_plan
    from .catalog.service import get_catalog

    if not getattr(series, "catalog_uuid", None):
        return None
    if extras is None:
        extras = await extras_wanted()
    try:
        return await asyncio.to_thread(build_plan, get_catalog().store, series.catalog_uuid, extras=extras)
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
    label = plan.label_for(source, str(release_id))
    if label is None:
        return f"{CATALOG_HOLD}: this release is no longer confirmed for any chapter; review it in Chapter sources"
    if chapter.canonical_uuid != plan.chapters[label].uuid:
        return f"{CATALOG_HOLD}: the catalog now maps this release to chapter {label}; review it in Chapter sources"
    return None


# ------------------------------------------------- Batch 3: library overview

def owned_labels(chapters) -> set[str]:
    """Chapter labels you have a file for (what "missing" is measured against)."""
    from .catalog.labels import label_from_number

    return {label for c in chapters if c.downloaded and (label := label_from_number(c.number))}


def is_leftover(series, chapter, known: set[str]) -> bool:
    """A wanted chapter row on a catalog-managed series that no site lists at
    all (``known``: every label any source lists, decided or not): old
    numbering that will never download. A chapter a site lists but that
    isn't confirmed yet (e.g. waiting for a second site) is never one."""
    from .catalog.labels import label_from_number

    return bool(series.catalog_controlled and chapter.monitored and not chapter.excluded
                and not chapter.downloaded and not chapter.canonical_uuid
                and label_from_number(chapter.number) not in known)


# revision: goes up whenever any row changes (the page reloads the list then)
_overview: dict = {"computing": False, "again": False, "computed_at": None, "series": [], "error": "",
                   "revision": 0}
# when each row was last recomputed on its own (after an answer): a full
# recount that started earlier must not put back what it read before that
_row_touched: dict[int, float] = {}
_job: dict = {"running": False, "kind": "", "done": 0, "total": 0, "ok": 0, "skipped": [], "error": ""}
JOB_KINDS = ("agree", "split", "control", "leftovers", "files", "fixfiles")


async def _library(series_id: int | None = None, *, series_ids: set[int] | None = None) -> list[dict]:
    """Every linked series with what the operational side knows about it
    (``series_id`` / ``series_ids``: just those; fork: it no longer reads
    the whole library to recompute a few rows)."""
    from sqlalchemy import select

    from .db import session_scope
    from .models import Chapter, Series

    async with session_scope() as session:
        series_q = (select(Series.id, Series.title, Series.catalog_uuid, Series.catalog_controlled,
                           Series.root_folder_id)
                    .where(Series.deletion_pending.is_(False)).where(Series.catalog_uuid.is_not(None))
                    .order_by(Series.title))
        chapters_q = select(Chapter.series_id, Chapter.number, Chapter.downloaded, Chapter.monitored,
                            Chapter.excluded, Chapter.canonical_uuid)
        if series_id is not None:
            series_ids = {series_id}
        if series_ids is not None:
            series_q = series_q.where(Series.id.in_(series_ids))
            chapters_q = chapters_q.where(Chapter.series_id.in_(series_ids))
        series = (await session.execute(series_q)).all()
        chapters = (await session.execute(chapters_q)).all() if series else []
    from .catalog.labels import label_from_number

    from .catalog.readiness import known_labels
    from .catalog.service import get_catalog

    owned: dict[int, set[str]] = {}
    candidates: dict[int, list[str]] = {}
    controlled = {s.id: s.catalog_uuid for s in series if s.catalog_controlled}
    for c in chapters:
        if c.downloaded:
            label = label_from_number(c.number)
            if label:
                owned.setdefault(c.series_id, set()).add(label)
        elif (c.series_id in controlled and c.monitored and not c.excluded and not c.canonical_uuid):
            candidates.setdefault(c.series_id, []).append(label_from_number(c.number) or "?")
    store = get_catalog().store

    def find_leftovers() -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        with store.read():  # one catalog.db connection for every series
            for sid, labels in candidates.items():
                known = known_labels(store, controlled[sid])
                kept = [label for label in labels if label not in known]
                if kept:
                    out[sid] = kept
        return out

    leftovers = await asyncio.to_thread(find_leftovers) if candidates else {}
    return [{"id": s.id, "title": s.title, "uuid": s.catalog_uuid, "controlled": bool(s.catalog_controlled),
             "owned": owned.get(s.id, set()), "leftovers": leftovers.get(s.id, []),
             "has_root": s.root_folder_id is not None} for s in series]


NO_ROOT = "No root folder: downloads have nowhere to go. Set one in the series' Edit."


def apply_root_check(r: dict, has_root: bool) -> dict:
    """A series without a root folder is never ready (catalog side can't know)."""
    if not has_root:
        r["bulk_ok"] = False
        r["reasons"] = [*r.get("reasons", []), NO_ROOT]
        if r.get("state") == "ready":
            r["state"] = "needs_review"
    return r


# ------------------------------------------- saved readiness (performance)
# A series' readiness is recalculated only when something it depends on
# changed: its catalog.db change counter (kept by triggers, see
# catalog/store.py), the global counter, the chapters you have, the day
# (time-based rules: 30-day staleness, 14-day waits) or the code. Results are
# saved in <data>/catalog/overview.json, so a restart shows the last overview
# at once and the next check only recalculates what changed.

OVERVIEW_FILE = "overview.json"
_saved: dict[str, tuple[str, dict]] = {}  # series uuid -> (key, readiness)
_algorithm: str | None = None
_loaded = False
_last_pass = {"calculated": 0}


def _algorithm_version() -> str:
    """Changes whenever the catalog code does (each build recalculates)."""
    global _algorithm
    if _algorithm is None:
        import hashlib
        from pathlib import Path

        digest = hashlib.sha1()
        here = Path(__file__).resolve().parent
        for path in sorted([here / "catalog_bridge.py", *(here / "catalog").glob("*.py")]):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
        _algorithm = digest.hexdigest()[:16]
    return _algorithm


def _owned_key(owned: set[str]) -> str:
    import hashlib

    return hashlib.sha1("\n".join(sorted(owned)).encode()).hexdigest()[:16]


def _readiness_key(changes: dict[str, int], uuid: str, owned: set[str], day: str) -> str:
    from .catalog.store import GLOBAL_CHANGES

    return "|".join((_algorithm_version(), day, str(changes.get(GLOBAL_CHANGES, 0)),
                     str(changes.get(uuid, 0)), _owned_key(owned)))


def _overview_path():
    from .catalog.service import get_catalog

    return get_catalog().store.path.parent / OVERVIEW_FILE


def _save_overview() -> None:
    """Blocking; written to a temp file and renamed, so a crash never leaves
    half a file. A failure only costs a full recount next time."""
    import json
    import os

    try:
        path = _overview_path()
        tmp = path.with_suffix(".json.partial")
        data = {"version": 1, "computed_at": _overview["computed_at"], "series": _overview["series"],
                "saved": {uuid: [key, r] for uuid, (key, r) in _saved.items()}}
        tmp.write_text(json.dumps(data, separators=(",", ":")))
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        log.warning("couldn't save the catalog overview: %s", exc)


def _load_overview() -> None:
    """Once per run: the last saved overview, shown until the first check."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    import json

    try:
        path = _overview_path()
        if not path.exists():
            return
        data = json.loads(path.read_text())
        if data.get("version") != 1:
            return
        _saved.update({uuid: (key, r) for uuid, (key, r) in data.get("saved", {}).items()})
        if not _overview["series"] and data.get("computed_at"):
            _overview.update(series=data.get("series", []), computed_at=data["computed_at"], from_disk=True)
            _overview["revision"] += 1
    except Exception as exc:  # noqa: BLE001
        log.warning("couldn't read the saved catalog overview: %s", exc)


def _readiness_rows(library: list[dict], *, force: bool = False) -> list[dict]:
    """Rows for these series. ``force``: recalculate even unchanged ones."""
    from datetime import datetime, timezone

    from .catalog.readiness import readiness
    from .catalog.service import get_catalog

    store = get_catalog().store
    day = datetime.now(timezone.utc).date().isoformat()
    out = []
    calculated = 0
    with store.read() as conn:  # one catalog.db connection for the whole pass
        # read before calculating: a change made meanwhile moves the counter
        # past the saved key, so it is recalculated next time
        changes = {r[0]: r[1] for r in conn.execute("SELECT series_uuid, seq FROM catalog_changes")}
        for s in library:
            key = _readiness_key(changes, s["uuid"], s["owned"], day)
            saved = _saved.get(s["uuid"])
            cached = saved[1] if saved and saved[0] == key and not force else None
            row, r = _readiness_row(store, readiness, s, cached)
            if cached is None:
                calculated += 1
                if r.get("state") != "error":
                    _saved[s["uuid"]] = (key, r)
            out.append(row)
    _last_pass["calculated"] = calculated
    return out


def _readiness_row(store, readiness, s: dict, cached: dict | None = None) -> tuple[dict, dict]:
    try:
        r = cached if cached is not None else readiness(store, s["uuid"], owned=s["owned"])
    except Exception as exc:  # noqa: BLE001 — one series never breaks the overview
        r = {"state": "error", "bulk_ok": False, "reasons": [f"{type(exc).__name__}: {exc}"],
             "questions": 0, "put_off": 0, "set_aside": 0, "kinds": {}, "agree": None, "split": None,
             "whole": None, "downloadable": 0, "held_parts": 0, "identity": "unknown", "collection": None}
    raw = r
    r = apply_root_check(dict(r), s.get("has_root", True))
    return {
        "id": s["id"], "title": s["title"], "controlled": s["controlled"],
        "leftovers": s["leftovers"], "owned": len(s["owned"]),
        **{k: r.get(k) for k in ("state", "bulk_ok", "reasons", "questions", "put_off", "set_aside",
                                 "kinds", "agree", "split", "whole", "downloadable", "held_parts",
                                 "identity")},
        "collected": (r.get("collection") or {}).get("outcome"),
    }, raw


async def refresh_overview(full: bool = False) -> None:
    """Recompute readiness for the whole library (background). The last
    result stays visible meanwhile. Fork: only series that changed are
    recalculated unless ``full``."""
    from .catalog.store import utcnow

    import time

    _load_overview()
    if _overview["computing"]:
        # asked again mid-recount: what it reads may already be out of date,
        # so one more recount follows this one
        _overview["again"] = True
        _overview["again_full"] = _overview.get("again_full", False) or full
        return
    _overview.update(computing=True, error="")
    try:
        while True:
            _overview["again"] = False
            started = time.monotonic()
            library = await _library()
            rows = await asyncio.to_thread(partial(_readiness_rows, library, force=full))
            fresher = {r["id"]: r for r in _overview["series"] if _row_touched.get(r["id"], 0) > started}
            _overview["series"] = [fresher.get(r["id"], r) for r in rows]
            _overview["computed_at"] = utcnow()
            _overview["from_disk"] = False
            _overview["revision"] += 1
            linked = {s["uuid"] for s in library}
            for uuid in [u for u in _saved if u not in linked]:
                del _saved[uuid]
            await asyncio.to_thread(_save_overview)
            log.info("Catalog overview: %d series (%d recalculated%s) in %.1fs", len(rows),
                     _last_pass["calculated"], ", full" if full else "", time.monotonic() - started)
            # Fork: System → Performance
            _last_pass.update(series=len(rows), seconds=round(time.monotonic() - started, 2),
                              full=bool(full), at=utcnow())
            if not _overview["again"]:
                break
            full = _overview.pop("again_full", False)
    except Exception as exc:  # noqa: BLE001
        log.warning("catalog overview failed: %s", exc)
        _overview["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _overview["computing"] = False


async def refresh_row(series_id: int) -> dict | None:
    """Recompute one series' row (after you answer one of its questions)."""
    return (await refresh_rows({series_id})).get(series_id)


async def refresh_rows(series_ids: set[int]) -> dict[int, dict]:
    """Recompute just these series' rows (fork: after a bulk action, instead
    of the whole library). A series no longer linked loses its row."""
    import time

    _load_overview()
    library = await _library(series_ids=set(series_ids))
    fresh = ({r["id"]: r for r in await asyncio.to_thread(partial(_readiness_rows, library, force=True))}
             if library else {})
    now = time.monotonic()
    for sid in series_ids:
        _row_touched[sid] = now
    rows = _overview["series"]
    kept = []
    for existing in rows:
        if existing["id"] in fresh:
            kept.append(fresh[existing["id"]])
        elif existing["id"] not in series_ids:
            kept.append(existing)
    seen = {r["id"] for r in kept}
    kept.extend(r for sid, r in fresh.items() if sid not in seen)
    _overview["series"] = kept
    _overview["revision"] += 1
    if _overview["computed_at"] is not None:
        await asyncio.to_thread(_save_overview)
    return fresh


def start_overview(full: bool = False) -> None:
    if not _overview["computing"]:
        _spawn(refresh_overview(full))
    elif full:
        _overview["again"] = _overview["again_full"] = True


def overview() -> dict:
    _load_overview()
    rows = _overview["series"]
    states: dict[str, int] = {}
    for r in rows:
        states[r["state"]] = states.get(r["state"], 0) + 1
    totals = {
        "series": len(rows),
        "states": states,
        "managed": sum(1 for r in rows if r["controlled"]),
        "questions": sum(r["questions"] or 0 for r in rows),
        "put_off": sum(r["put_off"] or 0 for r in rows),
        "ready_to_switch": sum(1 for r in rows if r["bulk_ok"] and not r["controlled"]),
        "agree_series": sum(1 for r in rows if r["agree"]),
        "split_series": sum(1 for r in rows if r.get("split")),
        "whole_series": sum(1 for r in rows if r.get("whole")),
        "set_aside": sum(r.get("set_aside") or 0 for r in rows),
        "leftovers": sum(len(r["leftovers"]) for r in rows),
    }
    return {"computing": _overview["computing"], "computed_at": _overview["computed_at"],
            "revision": _overview["revision"], "from_disk": bool(_overview.get("from_disk")),
            "error": _overview["error"], "totals": totals, "series": rows,
            "job": job_progress(), "collection": backfill_progress()}


# ------------------------------------------------------ Batch 3: bulk actions

def job_progress() -> dict:
    return {**_job, "skipped": list(_job["skipped"][-50:]), "skipped_count": len(_job["skipped"])}


def start_job(kind: str, items: list) -> dict:
    """One bulk action at a time, in the background, then the overview is
    recomputed. Each series is its own decision: one failing never stops
    the rest, and everything is logged per series and can be undone there."""
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown bulk action {kind!r}")
    if _job["running"]:
        return job_progress()
    _job.update(running=True, kind=kind, done=0, total=len(items), ok=0, skipped=[], error="")
    _spawn(_run_job(kind, items))
    return job_progress()


# Fork: a bulk action is saved to disk as it goes, so a restart part-way
# through picks it up at the next series instead of silently dropping the rest.
JOB_FILE = "bulk-job.json"
# renames/moves files on disk: never restarted on its own, the user runs it again
_NO_AUTO_RESUME = ("fixfiles",)


def _job_path():
    from .catalog.service import get_catalog

    return get_catalog().store.path.parent / JOB_FILE


def _save_job(kind: str, items: list, next_index: int) -> None:
    """Blocking; temp file + rename. A failure only means no resume."""
    import json
    import os

    try:
        path = _job_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"kind": kind, "items": items, "next": next_index,
                                   "ok": _job["ok"], "skipped": _job["skipped"]}))
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        log.debug("could not save catalog bulk action progress: %s", exc)


def _clear_job() -> None:
    try:
        _job_path().unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("could not clear catalog bulk action progress: %s", exc)


async def resume_interrupted_job() -> dict | None:
    """Called once at startup. Picks up a bulk action a restart cut short,
    at the first series it hadn't finished; the finished ones are not redone."""
    import json

    try:
        path = _job_path()
        if not path.exists():
            return None
        saved = json.loads(path.read_text())
        kind, items, nxt = saved["kind"], list(saved["items"]), int(saved["next"])
    except Exception as exc:  # noqa: BLE001
        log.warning("Ignoring unreadable saved catalog bulk action: %s", exc)
        _clear_job()
        return None
    if kind not in JOB_KINDS or _job["running"]:
        _clear_job()
        return None
    nxt = max(0, min(nxt, len(items)))
    skipped = list(saved.get("skipped") or [])
    ok = int(saved.get("ok") or 0)
    if nxt >= len(items):
        _clear_job()
        return None
    if kind in _NO_AUTO_RESUME:
        _job.update(running=False, kind=kind, done=nxt, total=len(items), ok=ok, skipped=skipped,
                    error=f"Interrupted by a restart after {nxt} of {len(items)} series. "
                          "Nothing was changed for the rest; run it again to finish them.")
        log.warning("Catalog bulk action %s was interrupted by a restart after %d of %d series; "
                    "not restarting it on its own (it changes files)", kind, nxt, len(items))
        _clear_job()
        return job_progress()
    log.info("Resuming catalog bulk action %s after a restart: %d of %d series left",
             kind, len(items) - nxt, len(items))
    _job.update(running=True, kind=kind, done=nxt, total=len(items), ok=ok, skipped=skipped, error="")
    _spawn(_run_job(kind, items, start=nxt))
    return job_progress()


async def _run_job(kind: str, items: list, start: int = 0) -> None:
    import time

    started = time.monotonic()
    touched: set[int] = set()
    try:
        await asyncio.to_thread(_save_job, kind, items, start)
        for index in range(start, len(items)):
            item = items[index]
            sid = item["series_id"] if isinstance(item, dict) else int(item)
            touched.add(sid)
            try:
                problem = await {"agree": _bulk_agree, "split": _bulk_split, "control": _bulk_control,
                                 "leftovers": _bulk_leftovers, "files": _bulk_files,
                                 "fixfiles": _bulk_fix_files}[kind](sid, item)
            except Exception as exc:  # noqa: BLE001
                problem = f"{type(exc).__name__}: {exc}"
            if problem:
                _job["skipped"].append({"series_id": sid, "reason": problem[:300]})
            else:
                _job["ok"] += 1
            _job["done"] += 1
            await asyncio.to_thread(_save_job, kind, items, index + 1)
        # finished (or failed below): nothing to resume. A shutdown cancels the
        # task instead, which skips this and leaves the file for next start.
        await asyncio.to_thread(_clear_job)
    except Exception as exc:  # noqa: BLE001
        _job["error"] = f"{type(exc).__name__}: {exc}"
        _clear_job()
    finally:
        log.info("Catalog bulk action %s: %d of %d done, %d skipped, in %.1fs", kind, _job["ok"],
                 _job["total"], len(_job["skipped"]), time.monotonic() - started)
        # Fork: only the series the action touched are recounted (the rest
        # didn't change); a full recount if there is no overview yet. The job
        # shows as running until its rows are up to date.
        try:
            if _overview["computed_at"] is None or _overview["computing"]:
                _job["running"] = False
                await refresh_overview()
            else:
                await refresh_rows(touched)
        except Exception as exc:  # noqa: BLE001
            log.warning("catalog overview rows after %s failed: %s", kind, exc)
        finally:
            _job["running"] = False


async def _series_uuid(series_id: int) -> str | None:
    from .db import session_scope
    from .models import Series

    async with session_scope() as session:
        series = await session.get(Series, series_id)
        return series.catalog_uuid if series is not None else None


async def _bulk_pattern(series_id: int, item, key: str) -> str | None:
    """Accept one pattern question for one series, only if it is still
    exactly what the preview showed."""
    from .catalog.review import ReviewError
    from .catalog.service import get_catalog

    uuid = await _series_uuid(series_id)
    if not uuid:
        return "not in the catalog"
    expected = item.get("expected") if isinstance(item, dict) else None
    try:
        await get_catalog().decide_pattern(uuid, key, True, expected)
    except ReviewError as exc:
        return str(exc)
    return None


async def _bulk_agree(series_id: int, item) -> str | None:
    """Accept "all sites agree" for one series."""
    from .catalog.review import AGREE_KEY

    return await _bulk_pattern(series_id, item, AGREE_KEY)


async def _bulk_split(series_id: int, item) -> str | None:
    """Accept "chapters released in parts" for one series."""
    from .catalog.review import SPLIT_KEY

    return await _bulk_pattern(series_id, item, SPLIT_KEY)


async def _bulk_control(series_id: int, item) -> str | None:
    """Let the catalog decide for one series, only if it is fully ready."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from .automation import chapter_is_wanted
    from .catalog.service import get_catalog
    from .db import session_scope
    from .jobs.tasks import acquire_series_lock
    from .models import HistoryEvent, Series

    lock = await acquire_series_lock(series_id)
    try:
        async with session_scope() as session:
            series = await session.scalar(
                select(Series).where(Series.id == series_id).options(selectinload(Series.chapters)))
            if series is None or not series.catalog_uuid:
                return "not in the catalog"
            if series.catalog_controlled:
                return "already managed by the catalog"
            if series.root_folder_id is None:
                return NO_ROOT
            ready = await get_catalog().readiness(series.catalog_uuid, owned_labels(series.chapters))
            if not ready["bulk_ok"]:
                return "not fully ready: " + " ".join(ready["reasons"])
            plan = await load_plan(series)
            synced = sync_controlled(series, plan, chapter_is_wanted)
            series.catalog_controlled = True
            session.add(HistoryEvent(
                series_id=series_id, event="catalog_control",
                detail=(f"on (bulk): {synced['created']} chapter(s) added, {synced['linked']} linked"
                        + (f"; conflicts: {'; '.join(synced['conflicts'])}" if synced["conflicts"] else ""))[:1000]))
            await session.commit()
    finally:
        lock.release()
    return None


async def _bulk_leftovers(series_id: int, item) -> str | None:
    """Stop wanting the chapter rows the catalog doesn't expect (excluded,
    not deleted: nothing on disk is touched and it can be undone per chapter)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from .catalog.labels import label_from_number
    from .db import session_scope
    from .jobs.tasks import acquire_series_lock
    from .models import HistoryEvent, Series

    lock = await acquire_series_lock(series_id)
    try:
        async with session_scope() as session:
            series = await session.scalar(
                select(Series).where(Series.id == series_id).options(selectinload(Series.chapters)))
            if series is None or not series.catalog_uuid:
                return "series not found"
            from .catalog.readiness import known_labels
            from .catalog.service import get_catalog

            known = await asyncio.to_thread(known_labels, get_catalog().store, series.catalog_uuid)
            rows = [c for c in series.chapters if is_leftover(series, c, known)]
            if not rows:
                return "nothing left over"
            for c in rows:
                c.excluded = True
                c.monitored = False
            labels = ", ".join(label_from_number(c.number) or "?" for c in sorted(rows, key=lambda c: c.number))
            session.add(HistoryEvent(series_id=series_id, event="catalog_leftovers",
                                     detail=f"stopped wanting {len(rows)} chapter(s) the catalog doesn't expect: "
                                            f"{labels}"[:1000]))
            await session.commit()
    finally:
        lock.release()
    return None


# ------------------------------------------------ catalog file check
#
# Files linked by number alone are checked against evidence of which
# catalog chapter they really are (see catalog/filecheck.py). Read-only
# evidence collection (user, 2026-12-10, pending the chapter/volume
# architecture review): only chapters.file_check is written. catalog_link is
# never set to "verified" here, and no file is moved, renamed, deleted,
# remapped or downloaded because of a result.

def _file_check(chapter) -> dict:
    import json

    try:
        data = json.loads(chapter.file_check or "{}")
    except ValueError:
        return {}
    # a check only describes the file it looked at
    return data if data.get("path") == (chapter.file_path or "") else {}


def file_verified(chapter) -> bool:
    """The evidence matches the linked chapter (evidence only, not a confirmation)."""
    return bool(chapter.downloaded and _file_check(chapter).get("v") == "verified")


def file_flag(chapter) -> dict | None:
    """The current check, when it says the file isn't (only) its chapter."""
    data = _file_check(chapter) if chapter.downloaded else {}
    return data if data.get("v") in ("disagree", "part", "combined") else None


def _set_check(chapter, v: str, labels: list[str], how: str) -> None:
    import json
    from datetime import datetime, timezone

    chapter.file_check = json.dumps({
        "v": v, "labels": labels, "how": how, "path": chapter.file_path or "",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})


def note_installed(series, chapter, *, checked: bool) -> None:
    """A new file was just installed for the chapter. ``checked``: it is a
    direct download that passed install_problem on a catalog-managed series
    (its release is confirmed for this chapter): that is recorded as
    evidence. Otherwise nothing is recorded; the old check no longer applies
    because it names the previous file."""
    if checked and controlled(series) and chapter.canonical_uuid:
        _set_check(chapter, "verified", [], "download")


async def check_series_files(series_id: int, *, read_titles: bool = True, recheck: bool = False) -> dict:
    """Check every linked chapter file of one series. Returns counts."""
    from pathlib import Path

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from . import origin as origin_mod
    from . import settings_service
    from .catalog.filecheck import FileFacts, build_index, check
    from .catalog.service import get_catalog
    from .db import session_scope
    from .filename import parse_filename
    from .jobs.tasks import acquire_series_lock
    from .models import Download, DownloadStatus, Series

    counts = {"checked": 0, "verified": 0, "disagree": 0, "part": 0, "combined": 0, "none": 0}
    lock = await acquire_series_lock(series_id)
    try:
        async with session_scope() as session:
            series = await session.scalar(
                select(Series).where(Series.id == series_id)
                .options(selectinload(Series.chapters), selectinload(Series.root_folder)))
            if series is None or not series.catalog_uuid:
                raise ValueError("not in the catalog")
            idx = await asyncio.to_thread(build_index, get_catalog().store, series.catalog_uuid)
            values = await settings_service.get_all(session)
            site = origin_mod.effective(series.root_folder, values)
            root = str(Path(series.root_folder.path)) if series.root_folder else ""
            last_dl: dict[int, tuple[str, str]] = {}
            for chapter_id, source, payload in (await session.execute(
                    select(Download.chapter_id, Download.source_name, Download.payload)
                    .where(Download.series_id == series_id, Download.status == DownloadStatus.DONE,
                           Download.chapter_id.is_not(None))
                    .order_by(Download.id))).all():
                last_dl[chapter_id] = (source, str(payload))
            todo = []
            for c in series.chapters:
                if not (c.downloaded and c.file_path and c.canonical_uuid):
                    continue
                label = idx.labels.get(c.canonical_uuid)
                if label is None:
                    continue
                current = _file_check(c)
                if not recheck and current.get("v") in ("verified", "disagree", "part", "combined"):
                    continue
                if str(current.get("how", "")).startswith("fixed"):
                    # relinked by "fix files that don't match" (file_fixes): the
                    # file was renamed, so its old evidence can't be found again
                    continue
                path = Path(c.file_path)
                dl = last_dl.get(c.id)
                came_from = c.file_source or ""
                facts = FileFacts(
                    label=label, stem=path.stem if path.suffix else path.name,
                    number=parse_filename(path.stem if path.suffix else path.name).chapter_number,
                    download=dl if dl and came_from == dl[0] else None,
                    # the folder's site, for files that were saved there by it
                    origin=site if site and c.file_path.startswith(root) and came_from in ("", site) else "",
                )
                todo.append((c, facts))

            def run() -> list:
                from .comicinfo import read_comicinfo

                out = []
                for c, facts in todo:
                    verdict = check(idx, facts)
                    if verdict.v == "none" and read_titles and not Path(c.file_path).is_dir():
                        try:
                            facts.title = read_comicinfo(Path(c.file_path)).title
                        except Exception:  # noqa: BLE001 - unreadable archive: no evidence
                            facts.title = None
                        if facts.title and not _independent_title(facts.title, c):
                            # Mangarr wrote it from the row's title, which a source gave
                            # by number: it says what the number says, nothing more
                            facts.title = None
                        if facts.title:
                            verdict = check(idx, facts)
                    out.append((c, verdict))
                return out

            for c, verdict in await asyncio.to_thread(run):
                _set_check(c, verdict.v, verdict.labels, verdict.how)
                counts["checked"] += 1
                counts[verdict.v] += 1
            await session.commit()
    finally:
        lock.release()
    return counts


def _independent_title(title: str, chapter) -> bool:
    """A ComicInfo title is evidence only when it didn't come from the row:
    a different title, or the row's title was itself read from the file."""
    from .catalog.filecheck import norm

    return norm(title) != norm(chapter.title) or (chapter.title_source or "") == "comicinfo"


async def _bulk_files(series_id: int, item) -> str | None:
    """Results are recorded per file (see file_report), not as skips."""
    await check_series_files(series_id, recheck=bool(isinstance(item, dict) and item.get("recheck")))
    return None


async def _bulk_fix_files(series_id: int, item) -> str | None:
    """Fix one series' "Don't match" files (file_fixes), planned afresh."""
    from . import file_fixes

    result = await file_fixes.apply_series(series_id)
    if result["errors"]:
        return "; ".join(f"{p['name']}: {p['reason']}" for p in result["problems"])
    return None


async def file_report(limit: int = 500) -> dict:
    """Library-wide counts and the files whose evidence disagrees."""
    from pathlib import Path

    from sqlalchemy import select

    from .db import session_scope
    from .models import Chapter, Series

    async with session_scope() as session:
        rows = (await session.execute(
            select(Chapter.id, Chapter.series_id, Chapter.number, Chapter.file_path, Chapter.downloaded,
                   Chapter.catalog_link, Chapter.file_check, Series.title)
            .join(Series, Series.id == Chapter.series_id)
            .where(Chapter.canonical_uuid.is_not(None), Chapter.downloaded.is_(True),
                   Series.catalog_uuid.is_not(None)))).all()
    counts = {"files": 0, "verified": 0, "unchecked": 0, "no_evidence": 0, "flagged": 0}
    flagged = []
    for r in rows:
        counts["files"] += 1
        data = _file_check(r)
        v = data.get("v")
        if v is None:
            counts["unchecked"] += 1
        elif v == "verified":
            counts["verified"] += 1
        elif v in ("disagree", "part", "combined"):
            counts["flagged"] += 1
            flagged.append({"chapter_id": r.id, "series_id": r.series_id, "series": r.title,
                            "number": r.number, "file": Path(r.file_path).name, "v": v,
                            "labels": data.get("labels", []), "how": data.get("how", "")})
        else:
            counts["no_evidence"] += 1
    flagged.sort(key=lambda f: (f["series"].casefold(), f["number"]))
    return {**counts, "items": flagged[:limit], "more": max(0, len(flagged) - limit)}
