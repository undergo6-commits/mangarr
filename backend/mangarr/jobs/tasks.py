"""Background tasks: series refresh, source linking, grabbing, download
processing, qBittorrent sync, and the monitor loop."""

import asyncio
import logging
import os
import re
import shutil
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import and_, func, or_, select, update as sa_update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import catalog_bridge, kavita_sync, notifications, settings_service
from .. import placeholders as placeholder_store
from .. import source_health, source_report
from ..automation import (
    FINISHED_SERIES_MODES,
    MERGED_FILE_SOURCE,
    apply_monitor_mode,
    chapter_is_wanted,
    finished_and_complete,
    is_upgrade,
    mergeable_volumes,
    needs_threshold_resolution,
    select_for_series,
    split_lines,
    split_names,
    upgrade_candidates,
)
from ..chapter_metadata import (
    apply_metadata_rows,
    apply_title,
    apply_volume,
    reconcile_decimal_volumes,
)
from ..db import session_scope
from ..download.direct import (
    PLACEHOLDER_MAX_PAGES,
    DuplicateChapterPagesError,
    PlaceholderPagesError,
    download_chapter_to_cbz,
)
from ..download.images import ImageOptimization
from ..download.qbittorrent import QbtClient
from ..download.torrent import magnet_btih_hex
from ..filename import parse_filename
from ..library.archive_members import ArchiveVersion, archive_version
from ..library.importer import import_torrent_payload
from ..library.matcher import (
    find_media_files, find_series_media_files, manual_pdf_mappings, match_files, pdf_file_identity,
    split_pdf_title_conflicts,
)
from ..library.naming import chapter_path, series_folder, templates_for, volume_filename
from ..chapter_authority import creation_filter, effective_mode as effective_chapter_mode
from ..chapter_list import fills_whole_gap
from ..release_groups import apply_listed_groups
from ..library.publish import publish_new_file
from ..library.volume_merge import merge_chapter_archives
from ..metadata.anilist import provider as anilist
from ..metadata.mangaupdates import provider as mangaupdates
from ..models import (
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    RootFolder,
    Series,
    SeriesFolder,
    SeriesSourceLink,
    SeriesStatus,
)
from ..sources import registry
from ..sources.base import DirectSource, SourceChapter
from ..titles import (
    alternate_titles,
    compute_title_variants,
    metadata_title_queries,
    metadata_titles,
    pick_title,
    plausible_title_match,
    set_display_title,
    source_title_key,
)
from ..torrent_selection import select_best_torrent
from ..util import finish_before_cancel, is_transient_error, normalize_title, run_file_work, safe_error_reason

if TYPE_CHECKING:
    from ..metadata_issues import ArchiveOwnership
from ..volumes import distribute_over_disk_volumes, select_labeled_volume_map

log = logging.getLogger(__name__)

# error text marking a download the user cancelled — it must not count as a
# source failure (which would stop the monitor from ever retrying that
# chapter on that source)
REMOVED_BY_USER = "removed by user"

# error prefix marking a direct download that never reached its source
# because the library root was unavailable (unmounted, or empty while
# files are expected) — not a source failure either, so once the library
# is back the monitor grabs that chapter from that source again
LIBRARY_UNAVAILABLE = "library unavailable"

# error prefixes of direct downloads the worker failed without asking the
# source: it was disabled, or the series has no root folder to write to
SOURCE_DISABLED = "source is disabled"
NO_ROOT_FOLDER = "series has no root folder configured"

# none of these are the source's fault, so the monitor's failed-grab block
# leaves them out
# fork: a catalog hold is a mapping question, not a source failure
NOT_SOURCE_FAILURES = (LIBRARY_UNAVAILABLE, SOURCE_DISABLED, NO_ROOT_FOLDER, catalog_bridge.CATALOG_HOLD)

ACTIVE_DOWNLOAD_STATUSES = (
    DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
)

# upgrades share the single direct queue with new chapters; a series that
# just had upgrades enabled must not flood it in one pass
UPGRADES_PER_PASS = 25

# a failed grab blocks that (chapter, source) pair, but not forever — sources
# fix broken chapters, so retry after a while (one request per window is cheap)
FAILED_GRAB_RETRY_AFTER = timedelta(days=7)

# ...unless the failure was transient (the source was down, timing out or
# rate-limiting us, or the download stalled): the chapter itself is probably
# fine, so it sits out the next hourly pass (other sources still serve it)
# and is retried on the one after. A chapter that keeps failing that way is
# broken on that source after all and gets the long block.
TRANSIENT_GRAB_RETRY_AFTER = timedelta(hours=2)
TRANSIENT_GRAB_ATTEMPTS = 3

# metadata (status, chapter/volume totals) goes stale without this; refreshed
# lazily during monitor passes rather than all at once
METADATA_REFRESH_AFTER = timedelta(days=7)

# a direct download that stops making progress (wedged connection, hung
# source, broken DB session) must not occupy the single queue worker forever:
# it blocks every queued download behind it while looking merely slow in the
# UI. Cancel it and fail visibly instead. Generous because a single page is
# allowed up to 3 attempts x 120s before it fails on its own.
DIRECT_STALL_TIMEOUT = timedelta(minutes=15)

# one monitor/refresh pass fetches each source's chapter list once and shares
# it between update_chapters() and grab_missing_chapters()
ChapterListCache = dict[tuple[str, str], list[SourceChapter]]

# a source that just failed with a transient error (down, timing out,
# rate-limiting us) is left alone for a few minutes instead of being asked
# again for every series in the pass: each attempt can sit through
# rl_request's whole back-off, so a few hundred series on one dead source
# could make a pass outlast the monitor interval. In-memory, by source name;
# the first call after the cooldown probes the source again.
SOURCE_COOLDOWN_SECONDS = 10 * 60.0
_source_retry_at: dict[str, float] = {}


class SourceCoolingDown(RuntimeError):
    """Raised instead of calling a source that just failed transiently."""


def _source_cooling_down(name: str) -> bool:
    return time.monotonic() < _source_retry_at.get(name, 0.0)


# Fork: recent transient download failures per source (monotonic times)
_download_failures: dict[str, list[float]] = {}
DOWNLOAD_FAILURE_BURST = 3
DOWNLOAD_FAILURE_WINDOW = 120.0


def _note_download_failure(name: str, exc: BaseException) -> None:
    """Fork: cool a source down after a burst of transient download failures
    (DOWNLOAD_FAILURE_BURST within DOWNLOAD_FAILURE_WINDOW seconds; upstream
    only cooled sources down for chapter-list and search failures), so a
    broken source stops the queue instead of failing item after item."""
    from ..sources.suwayomi import PREFIX as SUWA_PREFIX, is_server_failure

    now = time.monotonic()
    key = "suwayomi-server" if name.startswith(SUWA_PREFIX) and is_server_failure(exc) else name
    recent = [t for t in _download_failures.get(key, []) if now - t < DOWNLOAD_FAILURE_WINDOW]
    recent.append(now)
    _download_failures[key] = recent
    if len(recent) < DOWNLOAD_FAILURE_BURST:
        return
    _download_failures[key] = []
    if key == "suwayomi-server":
        names = [n for n in registry.DIRECT_SOURCES if n.startswith(SUWA_PREFIX)]
        if not any(_source_cooling_down(n) for n in names):
            log.warning("Suwayomi is failing (%s); pausing all Suwayomi sources for %d min",
                        exc, SOURCE_COOLDOWN_SECONDS // 60)
            source_health.record_pause("suwayomi", SOURCE_COOLDOWN_SECONDS / 60, "Suwayomi down")
        until = time.monotonic() + SOURCE_COOLDOWN_SECONDS
        for n in names:
            _source_retry_at[n] = until
        return
    _note_source_failure(name, exc)


# Fork: a site that refuses one series (HTTP 401/403) is normal; a site that
# refuses every series is blocking this server, and asking it again for each
# of hundreds of series floods the log (and can keep a block in place).
# REFUSAL_STREAK refusals in a row with no success in between pause it for
# REFUSAL_COOLDOWN_SECONDS. In-memory; System → Status shows paused sources.
REFUSAL_STATUS = frozenset({401, 403})
REFUSAL_STREAK = 8
REFUSAL_COOLDOWN_SECONDS = 60 * 60.0
_refusal_streak: dict[str, int] = {}
# name → (HTTP status, refusals in the streak) while paused for refusals
_refusing: dict[str, tuple[int, int]] = {}


def _refusal_status(exc: BaseException) -> int | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            status = current.response.status_code
            return status if status in REFUSAL_STATUS else None
        current = current.__cause__
    return None


def _note_source_success(name: str) -> None:
    _refusal_streak.pop(name, None)
    _refusing.pop(name, None)


def refusing_sources() -> dict[str, tuple[int, int]]:
    """Sources currently paused because they refused many requests in a row."""
    return {name: info for name, info in _refusing.items() if _source_cooling_down(name)}


def _note_source_failure(name: str, exc: BaseException) -> None:
    if is_transient_error(exc):
        if not _source_cooling_down(name):
            # once per cooldown: the series skipped during it log at debug
            log.warning("source %s is failing (%s); skipping it for %d min",
                        name, exc, SOURCE_COOLDOWN_SECONDS // 60)
            source_health.record_pause(name, SOURCE_COOLDOWN_SECONDS / 60, "failing")
        _source_retry_at[name] = time.monotonic() + SOURCE_COOLDOWN_SECONDS
        return
    status = _refusal_status(exc)
    if status is None:
        return
    streak = _refusal_streak.get(name, 0) + 1
    _refusal_streak[name] = streak
    if streak < REFUSAL_STREAK:
        return
    if not _source_cooling_down(name):
        log.warning(
            "source %s refused its last %d requests (HTTP %d); pausing it for %d min. "
            "If this keeps happening the site is blocking this server: turn it off "
            "in Settings → Sources", name, streak, status, REFUSAL_COOLDOWN_SECONDS // 60,
        )
        source_health.record_pause(name, REFUSAL_COOLDOWN_SECONDS / 60, f"refusing (HTTP {status})")
    _refusing[name] = (status, streak)
    _source_retry_at[name] = time.monotonic() + REFUSAL_COOLDOWN_SECONDS


class DownloadCancelled(RuntimeError):
    """Raised inside the direct worker when the user removes the queue item."""


class LibraryUnavailableError(RuntimeError):
    """Raised inside the direct worker when the library root has become
    unavailable since the download started."""


async def _raise_if_download_removed(session: AsyncSession, download_id: int) -> None:
    row = (
        await session.execute(
            select(Download.status, Download.error).where(Download.id == download_id)
        )
    ).one_or_none()
    # a vanished row was deleted out from under the worker; carrying on would
    # commit against rows that no longer exist and orphan the finished file
    if row is None:
        raise DownloadCancelled("download record was deleted")
    if row[0] == DownloadStatus.FAILED and row[1] == REMOVED_BY_USER:
        raise DownloadCancelled(REMOVED_BY_USER)


# Fork: the most one linked source may take to answer during a refresh. The
# sources are asked at the same time, so one slow site (a Suwayomi source
# waiting on Cloudflare, say) costs at most this long instead of stalling the
# whole refresh; it is simply asked again next time. Not a cooldown.
SOURCE_CALL_SECONDS = 90.0


async def _bounded(name: str, call, series_title: str = "") -> tuple[str, object, Exception | None]:
    from .. import source_health

    try:
        result = await asyncio.wait_for(call, SOURCE_CALL_SECONDS)
    except asyncio.TimeoutError:
        # Fork: counted, so a source that keeps doing this is pointed out
        source_health.record(name, True, series_title)
        return name, None, TimeoutError(
            f"no answer within {SOURCE_CALL_SECONDS:.0f}s; skipped this time"
        )
    except SourceCoolingDown as exc:
        return name, None, exc  # not asked at all
    except Exception as exc:  # noqa: BLE001 — reported per source by the caller
        source_health.record(name, False, series_title)  # it answered, if badly
        return name, None, exc
    source_health.record(name, False, series_title)
    return name, result, None


async def _list_chapters_cached(
    src: DirectSource, external_id: str, cache: ChapterListCache | None,
    series: Series, raw_out: dict | None = None,
) -> list[SourceChapter]:
    """A source's chapter listing, one release per chapter number: `series`
    applies its scanlation-group preferences (the cache keeps every group's
    copy, so the selection never leaks between series). A source that is
    cooling down is skipped even when its listing is cached: a volume-map or
    metadata failure later in the pass must keep grabs off it too.
    Fork (catalog): ``raw_out[src.name]`` receives the unfiltered listing, so
    the catalog can tell a release the group choice skipped from one the
    site removed."""
    if _source_cooling_down(src.name):
        raise SourceCoolingDown(f"{src.name} failed moments ago; skipped for now")
    key = (src.name, external_id)
    if cache is not None and key in cache:
        chapters = cache[key]
    else:
        try:
            chapters = await src.list_chapters(external_id)
        except Exception as exc:
            _note_source_failure(src.name, exc)
            raise
        _note_source_success(src.name)
        if cache is not None:
            cache[key] = chapters
    if raw_out is not None:
        raw_out[src.name] = chapters
    return select_for_series(chapters, series)


# ---------------------------------------------------------------- metadata

async def refresh_series_metadata(session: AsyncSession, series: Series) -> None:
    """Refresh from the series' metadata provider. MangaUpdates is primary:
    identity fields (title/description/cover/…) come from the provider the
    series was added with, so an AniList-era library keeps its titles, while
    progress fields (status, chapter/volume totals) prefer MangaUpdates —
    AniList only fills totals once a series finishes."""
    if series.mangaupdates_id is None:
        try:
            await link_mangaupdates(series)
        except Exception as exc:
            log.warning("mangaupdates link failed for %r: %s", series.title, exc)

    identity_from_mu = series.anilist_id is None and series.mangaupdates_id is not None
    mu_meta = None
    if series.mangaupdates_id is not None:
        mu_meta = await mangaupdates.get_series(str(series.mangaupdates_id))
    meta = mu_meta if identity_from_mu else (
        await anilist.get_series(str(series.anilist_id)) if series.anilist_id else None
    )
    if meta is not None:
        series.provider_title = meta.title
        variants = compute_title_variants(getattr(meta, "titles", None), meta.title, meta.alt_titles)
        series.title_english = variants["english"]
        series.title_romaji = variants["romaji"]
        series.title_native = variants["native"]
        series.description = meta.description
        series.status = SeriesStatus(meta.status)
        series.year = meta.year
        series.cover_url = meta.cover_url
        series.banner_url = meta.banner_url or series.banner_url
        series.genres = ",".join(meta.genres)
        series.total_chapters = meta.total_chapters
        series.total_volumes = meta.total_volumes
    if mu_meta is not None:
        # progress data: MangaUpdates wins whenever it knows more
        if mu_meta.status != "unknown":
            series.status = SeriesStatus(mu_meta.status)
        if mu_meta.total_chapters:
            series.total_chapters = max(mu_meta.total_chapters, series.total_chapters or 0)
        if mu_meta.total_volumes:
            series.total_volumes = max(mu_meta.total_volumes, series.total_volumes or 0)
    series.metadata_refreshed_at = datetime.now(timezone.utc)
    represented_title = ""
    if meta is not None:
        # Flush the metadata to take the SQLite writer lock, then read the
        # title fields again. They may have changed during the provider call.
        await session.flush()
        await session.refresh(series, ["title", "title_locked", "folder_name", "sort_title"])
        if not series.title_locked:
            values = await settings_service.get_all(session)
            pref = values.get("preferred_title_language", "provider")
            set_display_title(series, pick_title(pref, variants, series.provider_title))
        represented_titles = [meta.title, *variants.values()]
        if series.title in represented_titles:
            represented_title = series.title
        aliases = [*represented_titles, *meta.alt_titles]
    else:
        aliases = metadata_titles(series)
    if mu_meta is not None and mu_meta is not meta:
        aliases.extend(mu_meta.alt_titles)
    if meta is not None or mu_meta is not None:
        series.alt_titles = alternate_titles(represented_title, aliases)
    await session.commit()


def _metadata_is_stale(series: Series) -> bool:
    if series.metadata_refreshed_at is None:
        return True
    refreshed = series.metadata_refreshed_at
    if refreshed.tzinfo is None:  # SQLite returns naive datetimes
        refreshed = refreshed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - refreshed > METADATA_REFRESH_AFTER


async def link_mangaupdates(series: Series) -> bool:
    """Find the series on MangaUpdates by title (same matching philosophy as
    link_sources) and stamp its id. Returns True when linked."""
    titles = _titles_of(series)
    wanted = {nt for t in titles if (nt := normalize_title(t))}
    for query in titles[:4]:
        if not normalize_title(query):
            continue
        for cand in await mangaupdates.search(query, limit=10):
            cand_titles = {
                n for t in [cand.title, *cand.alt_titles] if (n := normalize_title(t))
            }
            if wanted & cand_titles:
                series.mangaupdates_id = int(cand.provider_id)
                log.info("Linked %r to mangaupdates:%s (%r)",
                         series.title, cand.provider_id, cand.title)
                return True
    return False


# ---------------------------------------------------------- source linking

def _titles_of(series: Series) -> list[str]:
    return metadata_title_queries(series)


# (series_id, source_name) → monotonic time before which auto-linking should
# not retry a source that yielded no match. Searching every source for every
# unlinkable series each monitor cycle is pure waste; the map is in-memory,
# so a restart (or an explicit user refresh, which bypasses it) retries.
LINK_RETRY_AFTER_SECONDS = 24 * 3600.0
_link_retry_at: dict[tuple[int, str], float] = {}
# Fork: series whose folder's source was searched by the folder name and had
# no such series (it may have dropped it). In-memory; the match check reads it.
ORIGIN_MISSING: set[int] = set()


async def link_sources(
    session: AsyncSession, series: Series, values: dict[str, str],
    respect_backoff: bool = False,
) -> None:
    """Auto-match the series on every enabled direct source it isn't linked to.

    `respect_backoff=True` (the scheduled monitor) skips sources that recently
    yielded no match; user-driven refreshes pass False to always retry. A
    source that just failed transiently is skipped either way (see
    SOURCE_COOLDOWN_SECONDS)."""
    linked = {sl.source_name for sl in series.source_links}
    titles = _titles_of(series)
    wanted = {key for title in titles if (key := source_title_key(title))}
    # Fork: a confirmed identity brings every name MangaBaka knows for the
    # series (e.g. "Reincarnator" for Past Life Returner), so a site using
    # one of them is recognized without searching more titles
    from ..catalog_identity import extra_titles

    wanted |= {key for title in extra_titles(series) if (key := source_title_key(title))}
    # Fork: the site this folder's files came from named the folder, so the
    # folder name is searched there first and counts as one of its titles
    from .. import origin

    origin_name = origin.effective(getattr(series, "root_folder", None), values)
    origin_title = origin.folder_title(series)
    if origin_name in linked:
        ORIGIN_MISSING.discard(series.id)
    for src in registry.enabled_direct_sources(values):
        if src.name in linked:
            continue
        backoff_key = (series.id, src.name)
        if respect_backoff and time.monotonic() < _link_retry_at.get(backoff_key, 0.0):
            continue
        if _source_cooling_down(src.name):
            continue
        match = None
        searched = False
        failure: Exception | None = None
        # try each known title variant until the source yields a match
        queries, src_wanted = titles[:4], wanted
        if src.name == origin_name and origin_title:
            queries = [origin_title, *[t for t in titles[:4] if t != origin_title]]
            if key := source_title_key(origin_title):
                src_wanted = wanted | {key}
        for query in queries:
            if not source_title_key(query):
                continue
            try:
                candidates = await src.search_series(query)
            except Exception as exc:
                log.warning("source %s search failed for %r: %s", src.name, query, exc)
                _note_source_failure(src.name, exc)
                failure = exc
                break
            _note_source_success(src.name)
            searched = True
            for cand in candidates:
                cand_titles = {key for t in [cand.title, *cand.alt_titles] if (key := source_title_key(t))}
                if src_wanted & cand_titles:
                    match = cand
                    break
            if match is None and candidates:
                # fall back to the top result only when its title plausibly IS
                # this series (spacing variants etc.) — a bare shared prefix
                # must not link "Berserk" to "Berserk of Gluttony"
                top = candidates[0]
                if plausible_title_match(top.title, query):
                    match = top
            if match:
                break
        if failure is not None:
            # a failed search is not "no match": try again once a source that
            # was merely down has cooled off, but give a broken search the
            # no-match window
            _link_retry_at[backoff_key] = time.monotonic() + (
                SOURCE_COOLDOWN_SECONDS if is_transient_error(failure)
                else LINK_RETRY_AFTER_SECONDS
            )
        elif match is None and searched:
            _link_retry_at[backoff_key] = time.monotonic() + LINK_RETRY_AFTER_SECONDS
        if src.name == origin_name:
            if match is not None:
                ORIGIN_MISSING.discard(series.id)
            elif searched and failure is None:
                ORIGIN_MISSING.add(series.id)
        if match:
            _link_retry_at.pop(backoff_key, None)
            from ..models import SeriesSourceLink

            # append via the relationship so the in-memory collection is
            # current for update_chapters() in the same pass
            series.source_links.append(
                SeriesSourceLink(
                    source_name=src.name,
                    external_id=match.external_id,
                    external_title=match.title,
                    external_url=match.url,
                )
            )
            log.info("Linked %r to %s:%s (%r)", series.title, src.name, match.external_id, match.title)
    await session.commit()


# ------------------------------------------------------------- chapter sync

# Fork: the scheduled pass asks a series' preferred source first and the other
# linked sources only when something calls for it (see _needs_other_sources),
# with a full check every FULL_SOURCE_CHECK_SECONDS and a folder scan when
# something changed or every FOLDER_SCAN_SECONDS. In memory, so the first pass
# after a restart checks everything, as before.
FULL_SOURCE_CHECK_SECONDS = 72 * 3600.0
FOLDER_SCAN_SECONDS = 24 * 3600.0
_full_check_at: dict[int, float] = {}
_other_sources_memo: dict[int, tuple[frozenset, frozenset]] = {}
_folder_scan_at: dict[int, float] = {}
PASS_STATS = {"series_partial": 0, "series_full": 0, "queries_skipped": 0, "scans_skipped": 0}
# Fork: the last finished new-chapter check (System → Performance)
LAST_PASS: dict = {}


def _full_check_due(series_id: int) -> bool:
    return time.monotonic() - _full_check_at.get(series_id, -1e18) >= FULL_SOURCE_CHECK_SECONDS


def _needs_other_sources(series: Series, existing: dict[float, Chapter],
                         preferred_chapters: list[SourceChapter]) -> bool:
    """Whether the other linked sources must be asked now, given what the
    preferred source lists: it lists chapters the series doesn't have (so the
    numbering rules need every list), or the series wants chapters it doesn't
    list. The same answer isn't asked again until it changes (a chapter no
    source has would otherwise ask every source every pass)."""
    numbers = {float(sc.number) for sc in preferred_chapters}
    new = frozenset(n for n in numbers if n not in existing)
    missing = frozenset(
        n for n, c in existing.items()
        if not c.excluded and c.monitored and not (c.downloaded and c.file_path)
        and n not in numbers
    )
    if not new and not missing:
        _other_sources_memo.pop(series.id, None)
        return False
    if _other_sources_memo.get(series.id) == (new, missing):
        return False
    _other_sources_memo[series.id] = (new, missing)
    return True


def _folder_scan_needed(series: Series, added: int) -> bool:
    """A scan adopts files that appeared on disk before the monitor decides
    what to download. Needed when chapters changed, when something wanted is
    available to download (so nothing already on disk is fetched again), or
    when the last scan is old."""
    if added or time.monotonic() - _folder_scan_at.get(series.id, -1e18) >= FOLDER_SCAN_SECONDS:
        return True
    return any(
        c.monitored and not c.excluded and not (c.downloaded and c.file_path) and c.available_sources
        for c in series.chapters
    )


async def update_chapters(
    session: AsyncSession, series: Series, values: dict[str, str],
    chapter_cache: ChapterListCache | None = None,
    *, preferred_first: bool = False,
) -> int:
    """Union chapter lists from linked sources into the DB. Returns # new.
    `preferred_first` (the scheduled pass) asks the series' preferred source
    first and skips the others when nothing calls for them."""
    # Keep excluded rows in this lookup as tombstones: sources may continue to
    # advertise them, but refreshes must neither recreate nor mutate them.
    existing = {c.number: c for c in series.chapters}
    added = 0
    links = {sl.source_name: sl for sl in series.source_links}
    volumes_off = settings_service.chapters_only(values)  # fork: chapters-only library
    enabled_sources = registry.enabled_direct_sources(values)
    # a source this series blocks still contributes chapter numbers and
    # metadata, but it never serves a grab, so it claims no availability
    blocked = set(split_names(series.blocked_sources))
    linked_sources = {src.name for src in enabled_sources if src.name in links} - blocked
    unverified_sources = {
        src.name for src in enabled_sources if getattr(src, "requires_chapter_verification", False)
    }
    claimable_sources = linked_sources - unverified_sources
    unverified_numbers: set[float] = set()
    availability = {
        number: {
            name
            for name in (chapter.available_sources or "").split(",")
            if name in claimable_sources
        }
        for number, chapter in existing.items()
        if not chapter.excluded
    }
    # Fork: fetch every list first, then decide which sources may add
    # chapters (chapter_authority) before applying them
    fetched: dict[str, list[SourceChapter]] = {}
    attempted = [src for src in enabled_sources if src.name in links]

    raw_lists: dict[str, list[SourceChapter]] = {}

    async def _fetch(sources):
        return list(await asyncio.gather(*(
            _bounded(src.name, _list_chapters_cached(
                src, links[src.name].external_id, chapter_cache, series, raw_lists,
            ), series.title)
            for src in sources
        )))

    # fork (catalog): lists already in this pass's cache are recorded as cached
    cached_keys = set(chapter_cache) if chapter_cache else set()
    preferred = None
    if preferred_first and not _full_check_due(series.id):
        preferred = next((src for src in registry.series_direct_sources(values, series)
                          if src.name in links and not _source_cooling_down(src.name)), None)
    results = []
    skipped = 0
    if preferred is not None:
        results = await _fetch([preferred])
        _, first_chapters, first_error = results[0]
        rest = [src for src in attempted if src.name != preferred.name]
        if first_error is None and rest and not _needs_other_sources(series, existing, first_chapters):
            skipped = len(rest)
        else:
            results += await _fetch(rest)
    else:
        results = await _fetch(attempted)
    if skipped:
        PASS_STATS["series_partial"] += 1
        PASS_STATS["queries_skipped"] += skipped
    else:
        PASS_STATS["series_full"] += 1
        _full_check_at[series.id] = time.monotonic()
    # fork (release_groups): every linked source answered in this pass
    groups_complete = not skipped and all(exc is None for _, _, exc in results)
    for name, chapters, exc in results:
        if exc is None:
            fetched[name] = chapters
        elif isinstance(exc, SourceCoolingDown):
            log.debug("chapter list skipped on %s for %r: %s", name, series.title, exc)
        else:
            log.warning("chapter list failed on %s for %r: %s", name, series.title, exc)
    if catalog_bridge.enabled(values):
        _record_catalog_observations(series, links, results, cached_keys, raw_lists)
    release_data = None
    if series.mangaupdates_id is not None:
        try:
            release_data = await mangaupdates.get_release_data(series.mangaupdates_id)
        except Exception as exc:
            log.warning("mangaupdates releases failed for %r: %s", series.title, exc)
            release_data = None
    allowed_new = creation_filter(
        effective_chapter_mode(series, values), fetched,
        [s.name for s in registry.series_direct_sources(values, series) if s.name in fetched],
        set(release_data.chapters) if release_data else None,
    )
    # fork (catalog, Batch 2): a catalog-controlled series takes its expected
    # chapters from your confirmed mappings, and each release counts for the
    # chapter it is mapped to, not the number the source gives it. If the
    # catalog can't be read, nothing is created or reassigned this pass.
    controlled = catalog_bridge.controlled(series)
    release_map: dict = {}
    catalog_blocked = False
    if controlled:
        try:
            plan = await catalog_bridge.load_plan(series)
        except catalog_bridge.CatalogUnavailable as exc:
            plan = None
            log.warning("catalog unavailable for %r (%s): chapters left as they are", series.title, exc)
        if plan is None:
            catalog_blocked = True
        else:
            synced = catalog_bridge.sync_controlled(series, plan, chapter_is_wanted)
            added += synced["created"]
            existing = {c.number: c for c in series.chapters}
            for number, chapter in existing.items():
                if not chapter.excluded:
                    availability.setdefault(number, set())
            release_map = catalog_bridge.release_chapters(series, plan)
            if synced["collisions"] or synced["conflicts"]:
                log.info("catalog: %r: %s", series.title, "; ".join(synced["collisions"] + synced["conflicts"]))
    for src in enabled_sources:
        if src.name not in fetched or catalog_blocked:
            continue
        source_chapters = fetched[src.name]
        # This source answered successfully, so its previous availability
        # claims can be replaced by the fresh list.  A transient source error
        # above deliberately preserves the last known state instead.
        for source_names in availability.values():
            source_names.discard(src.name)
        for sc in source_chapters:
            if controlled:
                ch = release_map.get((src.name, str(sc.external_id)))
                if ch is None:
                    continue  # not confirmed for a chapter: no row, no availability
                number = ch.number
                if ch.excluded:
                    continue
                apply_volume(ch, None if volumes_off else sc.volume, sc.source_name)
                apply_title(ch, sc.title, sc.source_name, series.title)
                if src.name in claimable_sources:
                    availability.setdefault(number, set()).add(src.name)
                elif src.name in linked_sources:
                    unverified_numbers.add(number)
                continue
            ch = existing.get(sc.number)
            if ch is None:
                if allowed_new is not None and not allowed_new(src.name, sc.number) \
                        and not fills_whole_gap(sc.number, existing):
                    # fork: this source may not add chapters, except a whole
                    # chapter the series only has decimals of (chapter_list)
                    continue
                ch = Chapter(
                    number=sc.number,
                    monitored=chapter_is_wanted(series, sc.number),
                )
                apply_volume(ch, None if volumes_off else sc.volume, sc.source_name)
                apply_title(ch, sc.title, sc.source_name, series.title)
                # append via the relationship so series.chapters is current for
                # the scan/backfill later in this same pass
                series.chapters.append(ch)
                existing[sc.number] = ch
                availability[sc.number] = set()
                added += 1
            else:
                if ch.excluded:
                    continue
                apply_volume(ch, None if volumes_off else sc.volume, sc.source_name)
                apply_title(ch, sc.title, sc.source_name, series.title)
            if src.name in claimable_sources:
                availability.setdefault(sc.number, set()).add(src.name)
            elif src.name in linked_sources:
                unverified_numbers.add(sc.number)

    # MangaUpdates tracks releases even when no direct source serves them
    # yet (or ever) — add those chapters so Wanted reflects reality
    if series.mangaupdates_id is not None:
        if release_data:
            for number, released_at in sorted(release_data.chapters.items()):
                ch = existing.get(number)
                if ch is None and controlled:
                    continue  # fork (catalog): only confirmed chapters are expected
                if ch is None:
                    ch = Chapter(
                        number=number,
                        monitored=chapter_is_wanted(series, number),
                        released_at=released_at,
                    )
                    series.chapters.append(ch)
                    existing[number] = ch
                    availability[number] = set()
                    added += 1
                elif ch.released_at is None and released_at is not None:
                    if not ch.excluded:
                        ch.released_at = released_at

    # Backfill volume numbers for chapters that came from sources without
    # volume data, and add placeholder chapter rows for explicit volume-map
    # chapters that fill gaps between known chapters. This covers licensed
    # series where MangaDex aggregate knows chapter numbers/volumes, but the
    # feed has no readable entries because chapters are external or removed.
    needs_volume_map = (
        added
        or any(c.volume is None for c in existing.values() if not c.excluded)
        or _has_internal_number_gap(existing)
    )
    if needs_volume_map and not volumes_off:
        _, volume_map, map_sources = await fetch_volume_map(
            series, values, skip_cooling_sources=True
        )
        if not controlled:  # fork (catalog): only confirmed chapters are expected
            added += _add_volume_map_gap_chapters(series, existing, volume_map, map_sources)
        # refine (and its decimal reconciliation) adds inferred entries the
        # sources never claimed — those fall back to the "disk-inferred" label
        volume_map = refine_volume_map_with_disk(series, volume_map)
        for number, ch in existing.items():
            if ch.excluded:
                continue
            if number in volume_map:
                apply_volume(ch, volume_map[number],
                             map_sources.get(number, "disk-inferred"))

    # Merge field-level metadata independently of chapter availability. This
    # is where Wikipedia supplies titles and VIZ supplies official volumes.
    # The fetches are independent (and usually cache hits), so run them
    # concurrently; results apply in source order for determinism.
    metadata_sources = [
        (src, links[src.name]) for src in enabled_sources
        if src.name in links and not _source_cooling_down(src.name)
    ]
    results = await asyncio.gather(
        *(src.get_chapter_metadata(link.external_id) for src, link in metadata_sources),
        return_exceptions=True,
    )
    for (src, _), rows in zip(metadata_sources, results):
        if isinstance(rows, BaseException):
            log.warning("chapter metadata failed on %s for %r: %s", src.name, series.title, rows)
            _note_source_failure(src.name, rows)
            continue
        apply_metadata_rows(
            (chapter for chapter in existing.values() if not chapter.excluded),
            rows,
            series.title,
            volumes=not volumes_off,
        )

    # Fork: which scanlation groups the sources list for each number (shown
    # on the series page). A pass that heard from every linked source
    # replaces the record; a partial one (a source skipped or failing) only
    # adds to it, so a missing list never erases a group.
    if fetched:
        apply_listed_groups(existing, fetched, groups_complete)

    for number, chapter in existing.items():
        if chapter.excluded:
            continue
        current = ",".join(sorted(availability.get(number, set())))
        if not current and number in unverified_numbers:
            current = None
        if chapter.available_sources != current:
            chapter.available_sources = current

    # "future" / "latest volume" chosen before any chapter was known (e.g. at
    # add time) resolve against the first chapter list that arrives
    if needs_threshold_resolution(series) and existing:
        apply_monitor_mode(series, existing.values())

    await session.commit()
    return added


def _record_catalog_observations(series: Series, links: dict, results, cached_keys: set,
                                 raw_lists: dict | None = None) -> None:
    """Fork: hand this pass's source lists to the catalog (background,
    read-only towards the library). Any failure is logged, never raised.
    The unfiltered lists only tell the catalog which releases still exist,
    so a scanlation-group choice never makes a release look removed."""
    try:
        observations = []
        for name, chapters, exc in results:
            link = links.get(name)
            if link is None:
                continue
            raw = raw_lists.get(name) if raw_lists and exc is None else None
            obs = catalog_bridge.provider_obs(
                name, link, chapters, exc, raw=raw,
                cached=(name, link.external_id) in cached_keys,
                display_name=registry.display_name(name),
            )
            if obs is not None:
                observations.append(obs)
        catalog_bridge.schedule(series.id, catalog_bridge.series_ref(series), observations,
                                [(name, str(link.external_id)) for name, link in links.items()])
    except Exception:  # noqa: BLE001
        log.warning("catalog: could not capture the refresh of %r", series.title, exc_info=True)


def _has_internal_number_gap(chapters: dict[float, Chapter], threshold: int = 3) -> bool:
    """Whether known integer chapters have a meaningful internal gap.

    Small holes are common for extras/decimal chapters; a larger gap is a
    signal to consult explicit volume-map metadata for missing chapter rows.
    """
    numbers = sorted(
        int(number) for number in chapters
        if number > 0 and number == int(number) and not chapters[number].excluded
    )
    return any(b - a > threshold for a, b in zip(numbers, numbers[1:]))


def _add_volume_map_gap_chapters(
    series: Series,
    existing: dict[float, Chapter],
    volume_map: dict[float, int],
    map_sources: dict[float, str] | None = None,
) -> int:
    """Create missing chapters explicitly named by a selected volume map.

    The map is not used to extend a series beyond the observed chapter span:
    it only fills holes between chapters already seen from a chapter/release
    source. That keeps MangaDex's all-language aggregate useful for licensed
    gaps without turning it into a speculative chapter generator.
    """
    active_numbers = [number for number, chapter in existing.items() if not chapter.excluded]
    if not active_numbers or not volume_map:
        return 0
    low, high = min(active_numbers), max(active_numbers)
    added = 0
    for number, volume in sorted(volume_map.items()):
        if number in existing or number < low or number > high or number <= 0:
            continue
        ch = Chapter(
            number=number, volume=volume,
            volume_source=(map_sources or {}).get(number, "disk-inferred"),
            monitored=chapter_is_wanted(series, number),
        )
        series.chapters.append(ch)
        existing[number] = ch
        added += 1
    return added


async def collect_volume_maps(
    series: Series, values: dict[str, str], skip_cooling_sources: bool = False,
) -> list[tuple[str, dict[float, int]]]:
    """Every linked source's volume data, labeled by source name, in priority
    order. MangaUpdates' per-release volume tags compete too — usually sparse,
    but listed last so structured source data (MangaDex aggregate) wins ties.
    `skip_cooling_sources` (the chapter refresh) leaves out a source that just
    failed transiently instead of asking it again."""
    links = {sl.source_name: sl for sl in series.source_links}
    maps: list[tuple[str, dict[float, int]]] = []
    asked = []
    for src in registry.enabled_direct_sources(values):
        link = links.get(src.name)
        if link is None:
            continue
        if skip_cooling_sources and _source_cooling_down(src.name):
            log.debug("volume map skipped on %s for %r: source cooling down",
                      src.name, series.title)
            continue
        asked.append((src, link))
    # Fork: asked at the same time, each with a time limit (SOURCE_CALL_SECONDS);
    # gather keeps priority order
    results = await asyncio.gather(*(
        _bounded(src.name, src.get_volume_map(link.external_id), series.title) for src, link in asked
    ))
    for name, volume_map, exc in results:
        if exc is not None:
            log.warning("volume map failed on %s for %r: %s", name, series.title, exc)
            if not isinstance(exc, TimeoutError):
                _note_source_failure(name, exc)
            continue
        if volume_map:
            maps.append((name, volume_map))
    if series.mangaupdates_id is not None:
        try:
            release_data = await mangaupdates.get_release_data(series.mangaupdates_id)
            if release_data.volume_anchors:
                maps.append(("mangaupdates", release_data.volume_anchors))
        except Exception as exc:
            log.warning("mangaupdates volume anchors failed for %r: %s", series.title, exc)
    return maps


async def fetch_volume_map(
    series: Series, values: dict[str, str], skip_cooling_sources: bool = False,
) -> tuple[str, dict[float, int], dict[float, str]]:
    """Authority-ranked chapter→volume assignments for a series.

    Returns (primary source name, mapping, per-chapter source labels) so
    callers can stamp honest provenance; see :mod:`mangarr.volumes`.
    """
    return select_labeled_volume_map(
        await collect_volume_maps(series, values, skip_cooling_sources)
    )


def _series_folders(series: Series) -> list[Path]:
    """Directories holding the series' files: the primary folder (adopting a
    matching pre-existing folder when the primary doesn't exist yet) plus any
    extra folders. Empty when no root folder is configured."""
    from ..library.scanner import find_existing_folder, resolve_folders

    if series.root_folder is None:
        return []
    root = Path(series.root_folder.path)
    extras = [f.path for f in series.extra_folders]
    folders = resolve_folders(root, series, extras)
    if not folders[0].exists() and not extras and not series.folder_pinned:
        found = find_existing_folder(root, series)
        if found:
            series.folder_name = found
            folders = resolve_folders(root, series, extras)
    return folders


async def root_expects_content(session: AsyncSession, series: Series) -> bool:
    """Whether the series' library root should hold files: any series in it —
    not just this one — has a downloaded chapter. A new series has none of its
    own, yet the root it shares can't be empty while its neighbours own files."""
    if any(c.downloaded and not c.excluded for c in series.chapters):
        return True
    owned = await session.execute(
        select(Chapter.id)
        .join(Series, Chapter.series_id == Series.id)
        .where(
            Series.root_folder_id == series.root_folder.id,
            Chapter.downloaded == True,  # noqa: E712
            Chapter.excluded == False,  # noqa: E712
        )
        .limit(1)
    )
    return owned.first() is not None


async def library_root_unavailable(session: AsyncSession, series: Series) -> str:
    """Why the series' library root can't be trusted right now ("" when it
    can, or when there is no root to protect) — see scanner.root_unavailable."""
    from ..library.scanner import root_unavailable

    if series.root_folder is None:
        return ""
    return root_unavailable(
        Path(series.root_folder.path),
        expect_content=await root_expects_content(session, series),
    )


def disk_volume_numbers(series: Series) -> set[int]:
    """Volume numbers of whole-volume archives present in the series' folders."""
    from ..library.scanner import resolve_volume_offsets

    volumes: set[int] = set()
    folders = _series_folders(series)
    offsets = (
        resolve_volume_offsets(Path(series.root_folder.path), series)
        if series.root_folder is not None else {}
    )
    chapters = [chapter for chapter in series.chapters if not chapter.excluded]
    manual_pdfs = manual_pdf_mappings(chapters)
    media, _ = split_pdf_title_conflicts(
        find_series_media_files(folders, chapters, offsets), [series.title, *metadata_titles(series)],
    )
    for mf in media:
        if manual_pdfs and mf.is_pdf and pdf_file_identity(mf.path) in manual_pdfs:
            continue
        if mf.coverage and mf.coverage.is_range and mf.coverage.volume and not mf.coverage.chapter:
            low, high = mf.coverage.volume
            volumes.update(range(low, high + 1))
        elif mf.volume_number is not None and mf.chapter_number is None:
            volumes.add(mf.volume_number)
    return volumes


def refine_volume_map_with_disk(
    series: Series, volume_map: dict[float, int]
) -> dict[float, int]:
    """Extend a source-derived volume map using the volume archives on disk:
    chapters the source couldn't place are distributed across the volumes the
    user's own files prove exist (see distribute_over_disk_volumes). Metadata
    alone is never extrapolated — with no matching files on disk, chapters
    the source can't place stay unassigned."""
    if not volume_map:
        return volume_map
    disk_volumes = disk_volume_numbers(series)
    if not disk_volumes:
        return reconcile_decimal_volumes(
            volume_map, (c.number for c in series.chapters if not c.excluded)
        )
    finished = series.status in (SeriesStatus.FINISHED, SeriesStatus.CANCELLED)
    complete = bool(
        finished and series.total_volumes and max(disk_volumes) >= series.total_volumes
    )
    fallback_rate = (
        series.total_chapters / series.total_volumes
        if series.total_chapters and series.total_volumes else None
    )
    mapping = distribute_over_disk_volumes(
        volume_map, [c.number for c in series.chapters if not c.excluded], disk_volumes,
        complete=complete, fallback_rate=fallback_rate,
    )
    return reconcile_decimal_volumes(
        mapping, (c.number for c in series.chapters if not c.excluded)
    )


async def reconcile_downloaded_files(session: AsyncSession, series: Series) -> int:
    """Clear downloaded state for chapters whose recorded media file is gone."""
    from ..library.scanner import chapters_under_folders, unavailable_extra_folders

    reason = await library_root_unavailable(session, series)
    if reason:
        log.warning("Not checking files of %r: %s", series.title, reason)
        return 0
    extras = (
        [Path(series.root_folder.path) / folder.path for folder in series.extra_folders]
        if series.root_folder is not None else []
    )
    protected = chapters_under_folders(series.chapters, unavailable_extra_folders(extras))
    candidates = [
        chapter for chapter in series.chapters
        if chapter.downloaded and not chapter.excluded and chapter not in protected
    ]
    paths = [chapter.file_path for chapter in candidates]
    # Fork: one stat per chapter over SMB adds up; do it in a worker thread.
    present = await asyncio.to_thread(
        lambda: [bool(path) and Path(path).is_file() for path in paths]
    )
    missing = 0
    for chapter, exists in zip(candidates, present):
        if not exists:
            chapter.downloaded = False
            chapter.file_path = ""
            missing += 1
    if missing:
        await session.commit()
        log.info("Marked %d missing file(s) for %r", missing, series.title)
    return missing


async def scan_series_folder(
    session: AsyncSession, series: Series, *, scan_issues: bool = True,
) -> bool:
    """Adopt existing library folders for the series and mark chapters that are
    already on disk as owned (so they aren't re-downloaded).

    The caller holds the series lock. Commit adoptions before releasing the
    archive lock so an editor sees all owners when it checks an archive.
    """
    from ..library.scanner import resolve_volume_offsets, scan_options, scan_series
    from ..metadata_issues import detect_series_issues, manual_archive_lock

    async with manual_archive_lock:
        folders = _series_folders(series)
        if not folders:
            return False
        root = Path(series.root_folder.path)
        expect_content = await root_expects_content(session, series)
        options = scan_options(series, await settings_service.get_all(session))
        # Fork: the folder walk touches every file on the (often SMB) library
        # share, so it runs in a worker thread instead of freezing the event
        # loop (and with it the web UI and every download).
        offsets = await asyncio.to_thread(resolve_volume_offsets, root, series)
        result = await asyncio.to_thread(
            scan_series,
            series, [chapter for chapter in series.chapters if not chapter.excluded],
            folders, offsets,
            root=root,
            expect_content=expect_content,
            **options,
        )
        # Fork: commit the adoptions now. Issue detection below reads every
        # archive in the series; with these changes still pending, its flush
        # would hold SQLite's write lock for that whole read and starve
        # downloads into "database is locked".
        await session.commit()
        if scan_issues and not result.root_unavailable:
            await detect_series_issues(session, series)
            await session.commit()
    return not result.root_unavailable


# series ids with a full refresh in flight, so the UI can show what's
# happening on an otherwise-empty freshly added series page. Endpoints that
# spawn the task pre-mark the id (create_task doesn't start synchronously);
# the task itself clears it.
REFRESHING: set[int] = set()
_SERIES_LOCKS: dict[int, asyncio.Lock] = {}


def series_lock(series_id: int) -> asyncio.Lock:
    lock = _SERIES_LOCKS.get(series_id)
    if lock is None:
        lock = asyncio.Lock()
        _SERIES_LOCKS[series_id] = lock
    return lock


async def acquire_series_lock(series_id: int) -> asyncio.Lock:
    lock = series_lock(series_id)
    await lock.acquire()
    return lock


async def try_acquire_series_lock(series_id: int) -> asyncio.Lock | None:
    lock = series_lock(series_id)
    if lock.locked():
        return None
    await lock.acquire()
    return lock


async def refresh_series_full(
    series_id: int, grab_missing: bool = False, only_monitored: bool = False,
    *, force_scan: bool = False,
) -> None:
    REFRESHING.add(series_id)
    lock = await acquire_series_lock(series_id)
    try:
        async with session_scope() as session:
            series = await _load_series(session, series_id)
            if series is None:
                return
            values = await registry.apply_settings(session)
            try:
                await refresh_series_metadata(session, series)
            except Exception as exc:
                log.warning("metadata refresh failed for series %d: %s", series_id, exc)
                # a failed commit (e.g. a duplicate mangaupdates id hitting the
                # unique index) leaves the session unusable until rolled back
                await session.rollback()
            chapter_cache: ChapterListCache = {}
            await link_sources(session, series, values)
            await update_chapters(session, series, values, chapter_cache)
            # adopt existing on-disk files before the monitor considers grabbing
            if force_scan or values.get("library_scan_on_add", "true") == "true":
                try:
                    await scan_series_folder(session, series)
                except Exception as exc:
                    log.warning("library scan failed for series %d: %s", series_id, exc)
            await reconcile_downloaded_files(session, series)
            if grab_missing and only_monitored:
                # an on-demand monitor pass (the library editor's "search
                # missing"): the series' monitoring mode still decides what is
                # wanted, so chapters it leaves out stay unwanted
                await grab_missing_chapters(
                    session, series, values, chapter_cache=chapter_cache,
                )
                if values.get("torrent_monitor_enabled") == "true":
                    await auto_grab_best_torrent(session, series, values, only_monitored=True)
            elif grab_missing:
                # explicit one-time search (e.g. "search for missing" at add
                # time): runs even for unmonitored series, whose chapters carry
                # monitored=False — the user asked for the missing content now
                torrent_grab = await auto_grab_best_torrent(session, series, values)
                await grab_missing_chapters(
                    session, series, values, only_monitored=False,
                    chapter_cache=chapter_cache,
                    exclude_numbers=(torrent_grab.coverage if torrent_grab else None),
                    allowed_series_download_id=(
                        torrent_grab.download_id if torrent_grab else None
                    ),
                )
    except Exception:
        # this runs as a fire-and-forget task: without this, the exception
        # would only surface when the task object is garbage-collected
        log.exception("full refresh of series %d failed", series_id)
    finally:
        lock.release()
        REFRESHING.discard(series_id)


async def scan_all_series() -> None:
    """Scan every series' folder to adopt on-disk files (background job)."""
    async with session_scope() as session:
        series_ids = (await session.scalars(select(Series.id).where(Series.deletion_pending.is_(False)))).all()
    scanned_ids = []
    for series_id in series_ids:
        async with series_lock(series_id), session_scope() as session:
            series = await _load_series(session, series_id)
            if series is not None:
                try:
                    if await scan_series_folder(session, series, scan_issues=False):
                        scanned_ids.append(series_id)
                except Exception as exc:
                    log.warning("library scan failed for series %d: %s", series_id, exc)
    await _scan_metadata_issues(scanned_ids)


async def scan_all_metadata_issues() -> None:
    """Fork: System → Tasks — re-check ComicInfo metadata for every series."""
    async with session_scope() as session:
        series_ids = list((await session.scalars(
            select(Series.id).where(Series.deletion_pending.is_(False))
        )).all())
    await _scan_metadata_issues(series_ids)


async def _scan_metadata_issues(series_ids: list[int]) -> None:
    """Build one ownership snapshot after all file mappings have been committed."""
    from ..metadata_issues import detect_series_issues, load_archive_ownership

    if not series_ids:
        return
    async with session_scope() as session:
        ownership = await load_archive_ownership(session)
    for series_id in series_ids:
        async with series_lock(series_id), session_scope() as session:
            try:
                series = await _load_series(session, series_id)
                if series is not None:
                    await detect_series_issues(session, series, ownership)
                    await session.commit()
            except Exception as exc:
                log.warning("metadata scan failed for series %d: %s", series_id, exc)


def _notify_kavita(values: dict[str, str], series: Series, reason: str = "import") -> None:
    """Ask Kavita to rescan this series once the current change is saved.

    Fork: queued, persisted and retried by kavita_sync (Kavita review
    KAV-01..08); it finds the series in Kavita by its folder, else by its
    title, folder name or provider title — never by alternate titles, which
    could match an unrelated series."""
    if series.root_folder_id is None:
        return
    kavita_sync.notify(values, series.id, reason)


async def _load_series(session: AsyncSession, series_id: int) -> Series | None:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(Series)
        .options(selectinload(Series.chapters), selectinload(Series.source_links),
                 selectinload(Series.root_folder), selectinload(Series.extra_folders))
        .where(Series.id == series_id, Series.deletion_pending.is_(False))
    )
    return result.scalar_one_or_none()


# ------------------------------------------------------------------- grabs

async def enqueue_direct(
    session: AsyncSession, series: Series, chapter: Chapter,
    source_name: str, external_id: str, url: str = "",
    commit: bool = True, group: str = "", upgrade: bool = False,
) -> Download:
    """Queue a direct download. `commit=False` lets bulk callers (the monitor)
    batch many grabs into one commit. `upgrade` marks a grab that replaces
    the chapter's current file."""
    title = f"{series.title} - Chapter {chapter.number:g}"
    if group:
        title += f" [{group}]"
    if upgrade:
        title += " (upgrade)"
    dl = Download(
        series_id=series.id,
        chapter_id=chapter.id,
        kind=DownloadKind.DIRECT,
        status=DownloadStatus.QUEUED,
        title=title,
        source_name=source_name,
        payload=external_id,
        release_group=group,
    )
    session.add(dl)
    detail = url or external_id
    if upgrade:
        detail = f"upgrade from {chapter.file_source}: {detail}"
    session.add(HistoryEvent(
        series_id=series.id, chapter_id=chapter.id, event="grabbed",
        source_name=source_name, detail=detail,
    ))
    if commit:
        await session.commit()
    return dl


def torrent_save_path(base: str, category: str) -> str | None:
    """Return the category's final path without duplicating its suffix.

    Older installations treated ``downloads_dir`` as the final category
    directory, while newer setup guidance treats it as the downloads root.
    Accept both forms so an existing ``/downloads/mangarr`` setting does not
    become ``/downloads/mangarr/mangarr`` after an upgrade.
    """
    base = base.strip()
    category = category.strip().strip("/")
    if not base:
        return None
    base = base.rstrip("/") or "/"
    if not category:
        return base
    if base != "/" and base.rsplit("/", 1)[-1] == category:
        return base
    return f"/{category}" if base == "/" else f"{base}/{category}"



async def submit_torrent(magnet: str, values: dict[str, str]) -> str:
    """Submit a magnet or torrent-file URL and return its normalized info hash.

    Kept separate from the database row creation so a failed torrent can be
    submitted again without replacing its Activity entry.
    """
    torrent_data = None
    if magnet.startswith(("http://", "https://")):
        from ..download.torrent import fetch_torrent

        magnet, torrent_hash, torrent_data = await fetch_torrent(magnet)
    else:
        torrent_hash = magnet_btih_hex(magnet)
    if not torrent_hash:
        raise ValueError("magnet link must include a valid btih info hash")
    client = QbtClient(
        values["qbittorrent_url"], values["qbittorrent_username"], values["qbittorrent_password"]
    )
    try:
        category = values["qbittorrent_category"]
        # put grabs in a category subfolder so they stay organized and separate
        # from other qBittorrent downloads, regardless of its auto-management.
        # A configured downloads folder wins over qBittorrent's default save
        # path — pick one on the library's filesystem so imports can hardlink.
        base = values.get("downloads_dir", "").strip() or await client.default_save_path()
        save_path = torrent_save_path(base, category)
        await client.ensure_category(category, save_path)
        if torrent_data is not None:
            await client.add_torrent(torrent_data, category=category, save_path=save_path)
        else:
            await client.add_magnet(magnet, category=category, save_path=save_path)
    finally:
        await client.close()
    return torrent_hash


async def enqueue_torrent(
    session: AsyncSession, series: Series | None, magnet: str, title: str, values: dict[str, str],
    source_name: str = "manual",
) -> Download:
    if series is not None and not await _series_accepts_downloads(session, series.id):
        raise DownloadCancelled("series no longer exists or is being deleted")
    torrent_hash = await submit_torrent(magnet, values)
    dl = Download(
        series_id=series.id if series else None,
        kind=DownloadKind.TORRENT,
        status=DownloadStatus.DOWNLOADING,
        title=title,
        source_name=source_name,
        payload=magnet,
        torrent_hash=torrent_hash,
    )
    session.add(dl)
    session.add(HistoryEvent(
        series_id=series.id if series else None, event="grabbed",
        source_name=source_name, detail=title,
    ))
    await session.commit()
    return dl


async def _series_accepts_downloads(session: AsyncSession, series_id: int) -> bool:
    with session.no_autoflush:
        return await session.scalar(
            select(Series.id).where(Series.id == series_id, Series.deletion_pending.is_(False))
        ) is not None


@dataclass(frozen=True)
class AutomaticTorrentGrab:
    download_id: int
    coverage: set[float]


async def auto_grab_best_torrent(
    session: AsyncSession, series: Series, values: dict[str, str],
    *, only_monitored: bool = False,
) -> AutomaticTorrentGrab | None:
    """Inspect torrent metadata and queue one best-coverage release.

    Returns the new download id and its expected chapter coverage. The id lets
    the caller distinguish this torrent from an older series-level download;
    older in-flight packs must continue to block duplicate direct grabs.
    """
    if (
        values.get("qbittorrent_enabled") != "true"
        or not series.root_folder
        or not registry.enabled_torrent_indexers(values)
    ):
        return None
    if catalog_bridge.controlled(series):
        # fork (catalog): a pack's coverage is read from chapter numbers in
        # file names, which the catalog can't vouch for: manual search only
        log.info("Not grabbing torrents automatically for %r: the catalog controls it", series.title)
        return None
    reason = await library_root_unavailable(session, series)
    if reason:
        log.warning("Not grabbing torrents for %r: %s", series.title, reason)
        return None
    existing_download = await session.scalar(
        select(Download.id)
        .where(
            Download.series_id == series.id,
            Download.status.in_([
                DownloadStatus.QUEUED,
                DownloadStatus.DOWNLOADING,
                DownloadStatus.IMPORTING,
            ]),
        )
        .limit(1)
    )
    if existing_download is not None:
        log.info(
            "automatic torrent search skipped for %r: download %d is in flight",
            series.title,
            existing_download,
        )
        return None
    failures = (await session.execute(
        select(Download.source_name, Download.payload, Download.torrent_hash).where(
            Download.series_id == series.id,
            Download.kind == DownloadKind.TORRENT,
            failed_grab_blocks(datetime.now(timezone.utc), include_series=True),
        )
    )).all()
    try:
        max_gib = int(values.get("torrent_auto_max_size_gib", "30"))
        min_seeders = int(values.get("torrent_auto_min_seeders", "1"))
        selection = await select_best_torrent(
            series,
            [chapter for chapter in series.chapters
             if not chapter.excluded and (chapter.monitored or not only_monitored)],
            registry.enabled_torrent_indexers(values),
            max_size_bytes=max_gib * 1024**3,
            min_seeders=max(1, min_seeders) if only_monitored else min_seeders,
            values=values,
            blocked_payloads={(source, payload) for source, payload, _ in failures},
            blocked_hashes={info_hash.lower() for _, _, info_hash in failures if info_hash},
        )
    except Exception as exc:
        log.warning("automatic torrent search failed for %r: %s", series.title, safe_error_reason(exc))
        return None
    if selection is None:
        if not any(
            chapter.volume is not None
            for chapter in series.chapters
            if not chapter.excluded
        ):
            log.info(
                "automatic torrent search found no exact chapter coverage for %r; "
                "volume-only releases cannot be scored without a chapter-to-volume map",
                series.title,
            )
        else:
            log.info(
                "automatic torrent search found no inspectable coverage for %r",
                series.title,
            )
        return None
    try:
        download = await enqueue_torrent(
            session, series, selection.release.magnet, selection.release.title, values,
            source_name=selection.release.source_name
        )
    except Exception as exc:
        log.warning("automatic torrent grab failed for %r: %s", series.title, safe_error_reason(exc))
        return None
    log.info(
        "automatic torrent selected %r for %r: %d chapter(s), %d seeder(s), %.2f GiB",
        selection.release.title,
        series.title,
        len(selection.coverage),
        selection.release.seeders,
        selection.release.size_bytes / 1024**3,
    )
    return AutomaticTorrentGrab(
        download_id=download.id,
        coverage=set(selection.coverage),
    )


# --------------------------------------------------------- direct downloads

# Fork: direct downloads run in parallel, at most one per source (so no site
# sees more traffic than before) and at most `direct_parallel_downloads` in
# total. source name -> the task downloading from it.
ACTIVE_DIRECT: dict[str, asyncio.Task] = {}
MAX_PARALLEL_DIRECT = 10
# Suwayomi sources all go through one Suwayomi server; more chapters at once
# than this overloaded it (its database closed under the load)
SUWAYOMI_PARALLEL = 2


async def queue_paused(session: AsyncSession) -> bool:
    return await settings_service.get(session, "queue_paused") == "true"


async def _direct_parallel_limit(session: AsyncSession) -> int:
    raw = await settings_service.get(session, "direct_parallel_downloads")
    try:
        return max(1, min(MAX_PARALLEL_DIRECT, int(raw or 1)))
    except (TypeError, ValueError):
        return 1


async def _direct_worker(download_id: int) -> None:
    async with session_scope() as session:
        dl = await session.get(Download, download_id)
        if dl is None or dl.status != DownloadStatus.QUEUED:
            return
        await _run_direct_download(session, dl)


def active_direct_count() -> int:
    return sum(1 for task in ACTIVE_DIRECT.values() if not task.done())


async def process_direct_queue() -> None:
    """Processes all queued direct downloads: one per source at a time, up to
    the configured number of sources in parallel. Stops starting new ones
    while the queue is paused; running downloads always finish."""
    while True:
        for name, task in list(ACTIVE_DIRECT.items()):
            if task.done():
                ACTIVE_DIRECT.pop(name, None)
                if not task.cancelled() and task.exception() is not None:
                    log.error("direct download worker for %s crashed", name,
                              exc_info=task.exception())
        busy = set(ACTIVE_DIRECT)
        # sources sitting out after transient failures start nothing new
        skip = busy | {name for name in list(_source_retry_at) if _source_cooling_down(name)}
        async with session_scope() as session:
            paused = await queue_paused(session)
            limit = await _direct_parallel_limit(session)
            dl = None
            if not paused and len(busy) < limit:
                query = (
                    select(Download.id, Download.source_name)
                    .where(Download.kind == DownloadKind.DIRECT,
                           Download.status == DownloadStatus.QUEUED)
                    .order_by(Download.id)
                    .limit(1)
                )
                if skip:
                    query = query.where(Download.source_name.not_in(skip))
                # every Suwayomi source is the same server: cap them together
                if sum(1 for name in busy if name.startswith("suwa-")) >= SUWAYOMI_PARALLEL:
                    query = query.where(Download.source_name.not_like("suwa-%"))
                dl = (await session.execute(query)).first()
        if dl is not None:
            download_id, source_name = dl
            ACTIVE_DIRECT[source_name] = asyncio.create_task(
                _direct_worker(download_id), name=f"direct-{source_name}-{download_id}",
            )
            continue
        if not ACTIVE_DIRECT:
            return
        # nothing more can start right now: wait for a worker to finish,
        # rechecking now and then so newly queued work, a resume, or a
        # raised limit is picked up while long downloads run
        await asyncio.wait(
            list(ACTIVE_DIRECT.values()), timeout=5, return_when=asyncio.FIRST_COMPLETED,
        )


async def _run_direct_download(session: AsyncSession, dl: Download) -> None:
    from ..metadata_issues import load_series_archive_ownership, manual_archive_lock

    download_id = dl.id
    source_name = dl.source_name
    values = await registry.apply_settings(session)
    series = await _load_series(session, dl.series_id) if dl.series_id else None
    chapter = await session.get(Chapter, dl.chapter_id) if dl.chapter_id else None
    source = registry.DIRECT_SOURCES.get(source_name)
    if series is None or chapter is None or chapter.excluded or source is None:
        dl.status = DownloadStatus.FAILED
        dl.error = "series/chapter/source no longer exists or chapter is excluded"
        await session.commit()
        return
    if values.get(f"source_{source_name}_enabled") != "true":
        dl.status = DownloadStatus.FAILED
        dl.error = f"{SOURCE_DISABLED}; enable it before retrying"
        await session.commit()
        return
    # fork (catalog): a catalog-controlled series only downloads releases
    # still confirmed for this chapter (checked again before installing)
    held = await catalog_bridge.install_problem(series, chapter, source_name, dl.payload)
    if held:
        dl.status = DownloadStatus.FAILED
        dl.error = held[:500]
        await session.commit()
        return
    series_id = series.id
    series_title = series.title  # fork: still readable after a rollback
    chapter_id = chapter.id

    root = series.root_folder.path if series.root_folder else None
    if not root:
        dl.status = DownloadStatus.FAILED
        dl.error = NO_ROOT_FOLDER
        await session.commit()
        return
    unavailable = await library_root_unavailable(session, series)
    if unavailable:
        # writing now would recreate the series folder on the bare mount point
        dl.status = DownloadStatus.FAILED
        dl.error = f"{LIBRARY_UNAVAILABLE}: {unavailable}"[:500]
        await session.commit()
        return

    # the root can also go away while the pages download. It is checked
    # again with every cancellation check, the last of which runs right
    # before the archive is written (write_cbz creates missing folders, so it
    # would recreate the series folder on the bare mount point), and when a
    # write fails (the library failed then, not the source)
    expect_content = await root_expects_content(session, series)

    def library_unavailable_now() -> str:
        from ..library.scanner import root_unavailable

        return root_unavailable(Path(root), expect_content=expect_content)

    # page fetches run concurrently and call back into ensure_not_cancelled /
    # on_progress; the shared AsyncSession is not task-safe, so every session
    # use in those callbacks is serialized through this lock
    db_lock = asyncio.Lock()
    last_progress_commit = 0.0
    last_cancel_check = 0.0
    last_activity = time.monotonic()

    async def ensure_not_cancelled(force: bool = False) -> None:
        nonlocal last_cancel_check
        if not force and time.monotonic() - last_cancel_check < 0.5:
            return
        async with db_lock:
            if not force and time.monotonic() - last_cancel_check < 0.5:
                return
            last_cancel_check = time.monotonic()
            await _raise_if_download_removed(session, download_id)
            excluded = await session.scalar(
                select(Chapter.excluded).where(Chapter.id == chapter_id)
            )
            if excluded:
                raise DownloadCancelled("chapter was excluded")

    async def check_still_wanted() -> None:
        await ensure_not_cancelled(force=True)
        # last and synchronous: nothing runs between it and the write
        reason = library_unavailable_now()
        if reason:
            raise LibraryUnavailableError(reason)

    claimed = await session.execute(
        sa_update(Download)
        .where(Download.id == download_id, Download.status == DownloadStatus.QUEUED)
        .values(status=DownloadStatus.DOWNLOADING)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        log.info("direct download %d was removed before the worker could start it", download_id)
        return
    await session.commit()
    await session.refresh(dl)
    log.info("direct download %d started from %s: %r ch %g",
             download_id, registry.display_name(source_name), series.title, chapter.number)

    async def on_progress(done: int, total: int) -> None:
        nonlocal last_progress_commit, last_activity
        last_activity = time.monotonic()
        await ensure_not_cancelled()
        # dl is only touched right before a throttled commit: a pending
        # progress change would be autoflushed by the next cancellation
        # check's SELECT, holding SQLite's write lock (and blocking every
        # other writer) until the next page finished. Skipped values were
        # never visible to other connections anyway.
        if done < total and time.monotonic() - last_progress_commit < 1.0:
            return
        async with db_lock:
            now = time.monotonic()
            if done < total and now - last_progress_commit < 1.0:
                return
            last_progress_commit = now
            # Fork: progress is cosmetic, so it is written through a separate
            # short-lived session and a busy database only skips this update.
            # Committing it on the download's own session let one "database
            # is locked" fail a chapter whose pages had all downloaded fine.
            try:
                async with AsyncSession(session.bind, expire_on_commit=False) as side:
                    await side.execute(
                        sa_update(Download)
                        .where(Download.id == download_id)
                        .values(progress=done / total)
                    )
                    await side.commit()
            except OperationalError as exc:
                log.debug("progress update for download %d skipped: %s", download_id, exc)

    async def check_destination_owner(dest: Path) -> ArchiveVersion | None:
        # A template that drops precision can map two chapters to one file.
        owner = await session.scalar(
            select(Chapter.number).where(
                Chapter.series_id == series_id,
                Chapter.id != chapter_id,
                Chapter.file_path == str(dest),
            )
        )
        if owner is not None:
            raise RuntimeError(
                f"{dest.name} already holds chapter {owner:g}; "
                "use a naming template that keeps chapter numbers distinct"
            )
        # Another series (or an alias) can map the same file; installing
        # would replace that chapter's archive with this download.
        try:
            dest_stat = dest.stat()
        except FileNotFoundError:
            return None
        ownership = await load_series_archive_ownership(session, series)
        version = archive_version(dest_stat)
        owners = ownership.owners.get(version[:2], set())
        others = owners - {chapter_id}
        if others or str(dest) in ownership.unavailable:
            raise RuntimeError(
                f"{dest.name} is mapped by another chapter or series; remap or rename "
                "that file before downloading this chapter"
            )
        if not owners:
            raise FileExistsError(f"{dest.name} already exists without a chapter mapping")
        return version

    def destination_path(directory: str) -> Path:
        return chapter_path(
            Path(directory),
            *templates_for(series, values),
            series.title, series.folder_name,
            chapter.number, chapter.volume, chapter.title,
        )

    staged: Path | None = None
    download_task: asyncio.Task | None = None
    try:
        if dl.direct_install is not None:
            async with series_lock(series_id), manual_archive_lock:
                await ensure_not_cancelled(force=True)
                if not await _recover_direct_install(session, dl):
                    raise LibraryUnavailableError("could not recover the interrupted archive install")
                await session.commit()
        # inside the try: a broken naming template must fail THIS download
        # (visibly, with an error) instead of crashing the queue worker and
        # leaving the row stuck in "downloading"
        dest = destination_path(root)
        await check_destination_owner(dest)
        # A scan must not adopt the download before the worker updates its
        # mapping. Keep it on the destination filesystem for atomic install.
        # Name it for the download so a retry overwrites what a crash left.
        staged = dest.with_name(f".mangarr-direct-{download_id}.staged")
        started_at = time.monotonic()  # fork: timing log
        # Fork: passed only when some are known, so stand-ins for the
        # downloader that predate the argument keep working
        known_placeholders = await placeholder_store.load(session, source_name)
        extra = {"placeholders": known_placeholders} if known_placeholders else {}
        if settings_service.chapters_only(values):
            extra["include_volume"] = False  # fork: chapters-only library
        if values.get("reject_duplicate_chapters", "true") == "false":
            extra["reject_duplicates"] = False  # fork: keep every download
        download_task = asyncio.create_task(download_chapter_to_cbz(
            source, dl.payload, series, chapter, staged,
            progress_cb=on_progress,
            cancel_cb=check_still_wanted,
            web_url="",
            optimization=ImageOptimization.from_settings(values),
            **extra,
        ))
        stall_seconds = DIRECT_STALL_TIMEOUT.total_seconds()
        while True:
            finished, _ = await asyncio.wait({download_task},
                                             timeout=min(15.0, stall_seconds))
            if finished:
                download_task.result()
                break
            if time.monotonic() - last_activity > stall_seconds:
                download_task.cancel()
                try:
                    await download_task
                except BaseException:
                    pass  # the stall, not the cancellation, is the error
                # a TimeoutError: a hung source is a transient failure
                raise TimeoutError(
                    f"stalled: no page finished for {stall_seconds / 60:g} minutes; "
                    "download cancelled so the queue can continue"
                )
        downloaded_at = time.monotonic()
        async with series_lock(series_id), manual_archive_lock:
            locked_at = time.monotonic()
            # A rename or manual mapping could have changed the current file
            # while pages were in flight. Install against the current mapping.
            await ensure_not_cancelled(force=True)
            await session.refresh(chapter)
            await session.refresh(series, ["root_folder_id", "root_folder", "folder_name", "title"])
            if series.root_folder is None or destination_path(series.root_folder.path) != dest:
                raise LibraryUnavailableError("the chapter destination changed while downloading")
            expected_destination = await check_destination_owner(dest)
            # fork (catalog): the mapping may have changed while pages downloaded
            held = await catalog_bridge.install_problem(series, chapter, source_name, dl.payload)
            if held:
                raise DownloadCancelled(held)
            await finish_before_cancel(asyncio.create_task(_install_direct_download(
                session, dl, series, chapter, staged, dest, check_still_wanted, expected_destination,
            )))
        # Fork: where the time went, for System → Logs
        log.info(
            "direct download %d done from %s: %r ch %g — download %.1fs, waited %.1fs "
            "for the library lock, install %.1fs",
            download_id, registry.display_name(source_name), series.title, chapter.number,
            downloaded_at - started_at, locked_at - downloaded_at,
            time.monotonic() - locked_at,
        )
    except DownloadCancelled as cancel_exc:
        await session.rollback()
        current = await session.get(Download, download_id)
        if current is not None and current.status == DownloadStatus.DOWNLOADING:
            await session.execute(
                sa_update(Download)
                .where(Download.id == download_id, Download.status == DownloadStatus.DOWNLOADING)
                .values(status=DownloadStatus.FAILED, error=str(cancel_exc))
            )
            await session.commit()
        log.info("direct download %d cancelled: %s", download_id, cancel_exc)
        return
    except DuplicateChapterPagesError as duplicate:
        # The duplicate check runs before the archive write. Only the failed
        # release changes here, so any existing copy of the chapter stays intact.
        await session.rollback()
        error = f"duplicate pages rejected: {duplicate}"[:500]
        rejected = await session.execute(
            sa_update(Download)
            .where(Download.id == download_id, Download.status == DownloadStatus.DOWNLOADING)
            .values(status=DownloadStatus.FAILED, error=error, transient_error=False)
            .execution_options(synchronize_session=False)
        )
        if rejected.rowcount != 1:
            await session.rollback()
            return
        session.add(HistoryEvent(
            series_id=series_id, chapter_id=chapter_id, event="duplicate_rejected",
            source_name=source_name, detail=error,
        ))
        await session.commit()
        log.warning("direct download %d rejected: %s", download_id, duplicate)
        # Fork: a very short chapter with another chapter's exact pages may be
        # a site's "not available" image. Once this source has sent the same
        # pages for a second chapter, refuse them from it, and point at the
        # file they matched, most likely that placeholder imported earlier.
        if (
            not isinstance(duplicate, PlaceholderPagesError)
            and duplicate.signature is not None
            and len(duplicate.signature) <= PLACEHOLDER_MAX_PAGES
        ):
            try:
                if await placeholder_store.learn(
                    session, source_name, duplicate.signature,
                    f"{series_id}:{duplicate.chapter_number:g}",
                ):
                    log.warning(
                        "%s sent the same %d page(s) for chapters of %r more than once: "
                        "treating them as a placeholder image from this source from now on. "
                        "%s (chapter %g) is probably that placeholder too; delete it and use "
                        "Scan Disk on the series to download the real chapter.",
                        registry.display_name(source_name), len(duplicate.signature),
                        series_title, duplicate.existing_path, duplicate.existing_number,
                    )
            except Exception:
                await session.rollback()
                log.exception("could not save the placeholder signature")
        await _queue_duplicate_fallback(session, series_id, download_id, error)
        return
    except Exception as exc:
        # a library that went away mid-download is not a source failure: mark
        # it like the check before the download does, so the monitor grabs
        # the chapter from this source again once the library is back
        if isinstance(exc, LibraryUnavailableError):
            unavailable = str(exc)
        elif isinstance(exc, OSError):
            unavailable = library_unavailable_now()
        else:
            unavailable = ""
        if unavailable:
            log.warning("direct download %d stopped, library unavailable: %s",
                        download_id, exc)
        else:
            log.exception("direct download %d failed", download_id)
        # a progress commit may have been cancelled mid-flight when the page
        # fetches were torn down; reset the session before recording failure
        await session.rollback()
        dl = await session.get(Download, download_id)
        if dl is None:
            return
        transient = is_transient_error(exc)
        if transient and not unavailable:
            # Fork: a source failing right now sits out SOURCE_COOLDOWN_SECONDS
            # so the queue stops failing item after item against it; when
            # Suwayomi itself is broken every Suwayomi source sits out.
            _note_download_failure(source_name, exc)
        if transient:
            # the TRANSIENT_GRAB_ATTEMPTS-th such failure of this chapter on
            # this source within FAILED_GRAB_RETRY_AFTER gets the long block
            earlier = await session.scalar(
                select(func.count()).select_from(Download).where(
                    Download.id != download_id,
                    Download.chapter_id == chapter_id,
                    Download.source_name == source_name,
                    Download.status == DownloadStatus.FAILED,
                    Download.error != REMOVED_BY_USER,
                    Download.transient_error == True,  # noqa: E712
                    Download.updated_at
                    >= datetime.now(timezone.utc) - FAILED_GRAB_RETRY_AFTER,
                )
            )
            transient = earlier + 1 < TRANSIENT_GRAB_ATTEMPTS
        dl.status = DownloadStatus.FAILED
        dl.error = (
            f"{LIBRARY_UNAVAILABLE}: {unavailable}" if unavailable else str(exc)
        )[:500]
        # a library failure never blocks the source (NOT_SOURCE_FAILURES)
        dl.transient_error = transient and not unavailable
        session.add(HistoryEvent(
            series_id=series_id, chapter_id=chapter_id, event="failed",
            source_name=source_name, detail=dl.error,
        ))
        await session.commit()
        # Fork: a source that keeps failing this series (lists chapters but
        # sends no pages, say) is blocked for this series only
        if not unavailable and not dl.transient_error and series_id is not None:
            try:
                await source_report.maybe_block_for_series(session, series_id, source_name)
            except Exception:
                await session.rollback()
                log.exception("could not check %s's failures for this series", source_name)
        # Fork: the chapter is now blocked on this source; try the next
        # source right away instead of waiting for the next monitor run
        if (not unavailable and not dl.transient_error and chapter_id is not None
                and values.get("auto_source_fallback") == "true"):
            await _queue_duplicate_fallback(session, series_id, download_id, dl.error)
        return
    finally:
        if download_task is not None and not download_task.done():
            download_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await download_task
        if staged is not None:
            for artifact in (staged, staged.with_suffix(".cbz.partial")):
                try:
                    artifact.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("could not remove staged download artifact %s: %s", artifact, exc)

    notifications.notify_import(values, series.id, f"Chapter {chapter.number:g}")
    _notify_kavita(values, series)


def _backup_direct_archive(dest: Path, backup: Path) -> None:
    if dest.is_symlink():
        # Preserve the link itself, including a relative target.
        backup.symlink_to(os.readlink(dest))
        return
    try:
        os.link(dest, backup)
    except OSError:
        shutil.copy2(dest, backup)


def _direct_entry_version(path: Path) -> ArchiveVersion | None:
    try:
        return archive_version(path.lstat())
    except FileNotFoundError:
        if not path.parent.is_dir():
            raise
        return None


def _remove_direct_backup(backup: Path) -> None:
    if not backup.parent.parent.is_dir():
        raise FileNotFoundError(f"download backup directory is unavailable: {backup.parent.parent}")
    backup.unlink(missing_ok=True)
    with suppress(FileNotFoundError):
        backup.parent.rmdir()


def _rollback_direct_archive(install: dict) -> None:
    dest = Path(install["destination"])
    current = _direct_entry_version(dest)
    backup = Path(install["backup"]) if install["backup"] else None
    if current == tuple(install["version"]):
        if backup is None:
            dest.unlink()
        else:
            if list(archive_version(backup.lstat())) != install["previous_versions"][-1]:
                raise FileExistsError(f"previous archive changed after it was backed up: {backup}")
            backup.replace(dest)
    elif (backup is not None and list(current or ()) not in install["previous_versions"]
          and os.path.lexists(backup)):
        raise FileExistsError(f"{dest.name} changed after publication. Previous archive: {backup}")
    if backup is not None:
        _remove_direct_backup(backup)


async def _recover_direct_install(session: AsyncSession, dl: Download) -> bool:
    from ..metadata_issues import load_archive_ownership

    install = dl.direct_install
    assert install is not None
    dest = Path(install["destination"])
    try:
        # An unmounted share can expose a different directory at the same
        # path. Keep the journal until the recorded directory is accessible.
        directory = await asyncio.to_thread(dest.parent.stat)
        if list(archive_version(directory)[:2]) != install["directory"]:
            raise FileNotFoundError(f"download directory changed: {dest.parent}")
        if dl.status == DownloadStatus.DONE:
            if install["backup"]:
                await run_file_work(_remove_direct_backup, Path(install["backup"]))
        else:
            current = await asyncio.to_thread(_direct_entry_version, dest)
            if current == tuple(install["version"]):
                ownership = await load_archive_ownership(session)
                if ownership.owners.get(current[:2], set()) - {dl.chapter_id}:
                    raise FileExistsError("another chapter now maps the interrupted download")
            await run_file_work(_rollback_direct_archive, install)
    except OSError as exc:
        log.warning("could not recover direct download %d at %s: %s", dl.id, install["destination"], exc)
        return False
    dl.direct_install = None
    return True


@asynccontextmanager
async def _publish_direct_archive(
    session: AsyncSession, dl: Download, staged: Path, dest: Path,
    expected_destination: ArchiveVersion | None,
    check_still_wanted: Callable[[], Awaitable[None]],
):
    """Publish for the database commit and undo our publication on failure."""
    backup = None
    previous_versions = []
    keep_backup = False
    try:
        if expected_destination is not None:
            original_entry = archive_version(dest.lstat())
            backup = Path(mkdtemp(dir=dest.parent, prefix=".mangarr-direct-rollback-")) / "previous"
            await run_file_work(_backup_direct_archive, dest, backup)
            previous_versions = [list(original_entry), list(archive_version(backup.lstat()))]
        await check_still_wanted()
        install = {
            "destination": str(dest.absolute()),
            "directory": list(archive_version(dest.parent.stat())[:2]),
            "version": list(archive_version(staged.lstat())),
            "backup": str(backup.absolute()) if backup else None,
            "previous_versions": previous_versions,
        }
        dl.direct_install = install
        await session.commit()
        await check_still_wanted()
        if list(archive_version(staged.lstat())) != install["version"]:
            raise FileExistsError(f"staged download changed while it was being installed: {staged.name}")
        if backup is None:
            publish_new_file(staged, dest)
        else:
            if (archive_version(dest.lstat()) != original_entry
                    or archive_version(dest.stat()) != expected_destination):
                raise FileExistsError(f"{dest.name} changed while the download was being installed")
            staged.replace(dest)
        try:
            yield
        except Exception:
            try:
                await run_file_work(_rollback_direct_archive, install)
            except OSError as exc:
                keep_backup = True
                log.warning("could not roll back uncommitted download at %s: %s", dest, exc)
            raise
    finally:
        if backup is not None and not keep_backup:
            try:
                _remove_direct_backup(backup)
            except OSError as exc:
                log.warning("could not clean up download backup %s: %s", backup, exc)


async def _install_direct_download(
    session: AsyncSession, dl: Download, series: Series, chapter: Chapter, staged: Path, dest: Path,
    check_still_wanted: Callable[[], Awaitable[None]],
    expected_destination: ArchiveVersion | None = None,
) -> None:
    from ..metadata_issues import load_archive_ownership

    # a file mangarr fetched itself is replaced outright; anything else (the
    # user's own files, a shared volume archive) stays where it is
    replaced = chapter.file_path if chapter.downloaded else ""
    replaced_source = chapter.file_source
    discard_replaced = bool(
        replaced and replaced != str(dest)
        and replaced_source in registry.DIRECT_SOURCES
    )
    replaced_version = None
    if discard_replaced:
        # Match owners by inode, like every other ownership check: another
        # chapter can reach this archive through a symlink or another path
        # spelling, and a re-syncing series still claims its archives.
        ownership = await load_archive_ownership(session)
        replaced_version = ownership.versions.get(replaced)
        discard_replaced = (
            replaced_version is not None
            and ownership.owners.get(replaced_version[:2]) == {chapter.id}
        )
    async with _publish_direct_archive(session, dl, staged, dest, expected_destination, check_still_wanted):
        completion = {"status": DownloadStatus.DONE, "progress": 1.0, "error": ""}
        # Keep the journal for replacements until recovery can verify that
        # any backup left between the commit and cleanup has been removed.
        if expected_destination is None:
            completion["direct_install"] = None
        claimed = await session.execute(
            sa_update(Download)
            .where(Download.id == dl.id, Download.status == DownloadStatus.DOWNLOADING)
            .values(**completion)
            .execution_options(synchronize_session="evaluate")
        )
        if claimed.rowcount != 1:
            raise DownloadCancelled("download left the active queue before installation completed")
        chapter.downloaded = True
        chapter.file_path = str(dest)
        chapter.file_source = dl.source_name
        chapter.file_group = dl.release_group
        catalog_bridge.note_installed(series, chapter, checked=True)  # fork (catalog file check)
        session.add(HistoryEvent(
            series_id=series.id, chapter_id=chapter.id, event="imported",
            source_name=dl.source_name, detail=str(dest),
        ))
        if replaced:
            session.add(HistoryEvent(
                series_id=series.id, chapter_id=chapter.id, event="upgraded",
                source_name=dl.source_name,
                detail=(
                    f"from {replaced_source or 'an existing file'}; previous file "
                    f"{'removed' if discard_replaced else 'kept'}: {replaced}"
                ),
            ))
        await session.commit()
    if discard_replaced:
        previous = Path(replaced)
        try:
            if archive_version(previous.stat()) == replaced_version:
                previous.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not remove replaced file %s: %s", replaced, exc)


# --------------------------------------------------------------- qbt sync

# a torrent this long gone from qBittorrent (deleted there, or an add that
# never registered) will not come back; without a limit the download would sit
# in "downloading" forever — and a series-level zombie blocks all grabs for
# its series. Counters are in-memory: a restart just re-counts from zero.
TORRENT_MISSING_LIMIT = 8  # consecutive sync passes (~1 min at 8s intervals)
_torrent_missing_counts: dict[int, int] = {}

# completed torrents whose content path isn't visible from this container may
# just be a slow mount — but after this many passes it's a config problem, so
# fail with the path in the error instead of retrying silently forever
IMPORT_PATH_MISSING_LIMIT = 40  # ~5 min at 8s intervals
_import_path_missing_counts: dict[int, int] = {}

# the torrent downloads sync_qbittorrent tracks; any other status was settled
# elsewhere (the user removed it from the queue, or a pass finished it)
SYNCED_TORRENT_STATUSES = (
    DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
)


async def _update_if_still_synced(session: AsyncSession, dl: Download, **values) -> bool:
    """Write `values` to a torrent download and commit, but only while it is
    still in SYNCED_TORRENT_STATUSES. Returns whether the row was updated.

    The sync loads its downloads once and then awaits qBittorrent for each
    one, so the user may remove a download from the queue (in the API's own
    session) after it was loaded. Writing the status through `dl` would flush
    its stale value over that removal; this checks and writes in one UPDATE,
    so a removal that committed first stands."""
    result = await session.execute(
        sa_update(Download)
        .where(Download.id == dl.id, Download.status.in_(SYNCED_TORRENT_STATUSES))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if result.rowcount != 1:
        return False
    # later writes through `dl` are diffed against what it holds
    await session.refresh(dl, ["status", "error"])
    return True


async def sync_qbittorrent() -> None:
    async with session_scope() as session:
        values = await registry.apply_settings(session)
        if values["qbittorrent_enabled"] != "true":
            return
        result = await session.execute(
            select(Download).where(
                Download.kind == DownloadKind.TORRENT,
                Download.status.in_(SYNCED_TORRENT_STATUSES),
            )
        )
        downloads = result.scalars().all()
        if not downloads:
            return
        client = QbtClient(
            values["qbittorrent_url"], values["qbittorrent_username"],
            values["qbittorrent_password"],
        )
        try:
            for dl in downloads:
                if not dl.torrent_hash:
                    continue
                torrent = await client.get_torrent(dl.torrent_hash)
                if torrent is None:
                    misses = _torrent_missing_counts.get(dl.id, 0) + 1
                    _torrent_missing_counts[dl.id] = misses
                    if misses >= TORRENT_MISSING_LIMIT:
                        _torrent_missing_counts.pop(dl.id, None)
                        if await _update_if_still_synced(
                            session, dl, status=DownloadStatus.FAILED,
                            error="torrent not found in qBittorrent (removed externally?)",
                        ):
                            log.warning("torrent download %d (%r) vanished from qBittorrent; "
                                        "marking failed", dl.id, dl.title)
                    continue
                _torrent_missing_counts.pop(dl.id, None)
                dl.progress = torrent.progress
                if torrent.is_complete and torrent.content_path:
                    # import only the torrent's own files: under qBittorrent's
                    # "Don't create subfolder" layout content_path is the shared
                    # category folder, holding every other torrent's payload too
                    # (no save_path reported: keep the old whole-folder import)
                    files = [Path(torrent.save_path) / name
                             for name in await client.torrent_files(torrent.hash)
                             ] if torrent.save_path else None
                    # the import maps files onto the series' chapter rows, which
                    # a resync deletes and rebuilds under the series lock (and
                    # refuses to start while a torrent is IMPORTING): hold the
                    # lock from that transition until the import commits, or
                    # leave the torrent for a later sync while the lock is busy
                    lock = (await try_acquire_series_lock(dl.series_id)
                            if dl.series_id else None)
                    if dl.series_id and lock is None:
                        log.debug("torrent download %d: series %d is busy; importing "
                                  "on a later sync", dl.id, dl.series_id)
                        await session.commit()
                        continue
                    try:
                        if not await _update_if_still_synced(
                            session, dl, status=DownloadStatus.IMPORTING,
                        ):
                            log.info("torrent download %d left the queue during sync; "
                                     "not importing it", dl.id)
                            continue
                        await _import_torrent(session, dl, Path(torrent.content_path),
                                              values, files=files)
                    finally:
                        if lock is not None:
                            lock.release()
                else:
                    await session.commit()
        finally:
            await client.close()


def _place_torrent_files(content_path, series, chapters, *args, **kwargs):
    """Place files and resolve shared-archive ownership off the event loop."""
    versions: dict[Path, ArchiveVersion] = {}
    placed = import_torrent_payload(
        content_path, series, chapters, *args, **kwargs, destination_versions=versions,
    )
    # Unknown imports retain decorations from the series title. Re-parsing
    # those names could turn a title such as C3 into invented ownership.
    shared = [dest for dest, chapter, volume in placed if chapter is None
              and (volume is not None or parse_filename(dest.stem).is_range)]
    matches = match_files(
        [media for dest in shared for media in find_media_files(dest, include_pdfs=False)], chapters
    )
    coverage = {str(m.media.path): [c.id for c in m.covered_chapters] for m in matches.matched}
    return placed, coverage, versions


def _check_torrent_destinations(versions: dict[Path, ArchiveVersion]) -> None:
    for path, version in versions.items():
        if archive_version(path.stat()) != version:
            raise FileNotFoundError(f"library archive changed while importing: {path}")


def _torrent_payload_overlaps_library(
    content_path: Path, library_paths: set[Path], files: list[Path] | None,
) -> bool:
    """Whether a torrent can read metadata from an existing library archive."""
    try:
        library_dirs = {path.resolve() for path in library_paths}
        if files is not None:
            return any(
                path.is_relative_to(folder)
                for path in (file.resolve() for file in files)
                for folder in library_dirs
            )
        payload = content_path.resolve()
        return any(
            payload.is_relative_to(folder) or folder.is_relative_to(payload)
            for folder in library_dirs
        )
    except (OSError, RuntimeError):
        # Let the importer handle path errors with the usual retry policy.
        return True


async def _import_torrent(
    session: AsyncSession, dl: Download, content_path: Path, values: dict[str, str],
    files: list[Path] | None = None,
) -> None:
    from ..metadata_issues import manual_archive_lock

    series = await _load_series(session, dl.series_id) if dl.series_id else None
    if series is None or not series.root_folder:
        dl.status = DownloadStatus.FAILED
        dl.error = "torrent has no linked series/root folder; import manually"
        await session.commit()
        return
    unavailable = await library_root_unavailable(session, series)
    if unavailable:
        # an unmounted library is transient: keep the finished torrent and
        # retry the import on a later sync instead of writing beside the mount
        dl.status = DownloadStatus.DOWNLOADING
        dl.error = f"waiting for the library: {unavailable}"[:500]
        await session.commit()
        return
    if not content_path.exists():
        # path as seen by qBittorrent may not be mounted here yet — retry a
        # while, then fail visibly (a path mapping problem never resolves)
        misses = _import_path_missing_counts.get(dl.id, 0) + 1
        _import_path_missing_counts[dl.id] = misses
        if misses >= IMPORT_PATH_MISSING_LIMIT:
            _import_path_missing_counts.pop(dl.id, None)
            dl.status = DownloadStatus.FAILED
            dl.error = (f"content path not visible from mangarr: {content_path} — "
                        "check that qBittorrent's download path is mounted here")
        else:
            dl.error = f"content path not found: {content_path}"
        await session.commit()
        return
    # The caller holds the destination series lock throughout, but a legacy
    # payload can also be repaired in another series' root or extra folder.
    library_root = Path(series.root_folder.path)
    library_paths = {Path(path) for path in await session.scalars(select(RootFolder.path))}
    extra_folders = await session.execute(
        select(RootFolder.path, SeriesFolder.path)
        .select_from(SeriesFolder)
        .join(Series, Series.id == SeriesFolder.series_id)
        .join(RootFolder, RootFolder.id == Series.root_folder_id)
    )
    library_paths.update(Path(root) / folder for root, folder in extra_folders)
    protects_inputs = await asyncio.to_thread(
        _torrent_payload_overlaps_library, content_path, library_paths, files,
    )
    async with AsyncExitStack() as archive_guard:
        if protects_inputs:
            await archive_guard.enter_async_context(manual_archive_lock)

        # copy mode, a cross-device hardlink fallback and image packing rewrite
        # every byte (and the duplicate preflight reads every archive); for a
        # multi-GB payload that would freeze the API, the queue and this sync, so
        # it runs off the loop. ORM objects aren't thread-safe: the importer gets
        # plain snapshots, and the chapters it matched are mapped back to this
        # session's objects for the updates below.
        candidates = {chapter.id: chapter for chapter in series.chapters if not chapter.excluded}
        try:
            if protects_inputs:
                await _raise_if_download_removed(session, dl.id)
            try:
                placed, coverage, versions = await run_file_work(
                    _place_torrent_files,
                    content_path,
                    SimpleNamespace(title=series.title, folder_name=series.folder_name),
                    [
                        SimpleNamespace(id=chapter.id, number=chapter.number,
                                        volume=chapter.volume, title=chapter.title,
                                        downloaded=chapter.downloaded, file_path=chapter.file_path)
                        for chapter in candidates.values()
                    ],
                    library_root,
                    *templates_for(series, values),
                    import_mode=values.get("import_mode", "hardlink"), files=files,
                )
                # External copies run without the archive lock. Recheck the
                # installed versions under it before publishing their mappings.
                if not protects_inputs:
                    await archive_guard.enter_async_context(manual_archive_lock)
                await asyncio.to_thread(_check_torrent_destinations, versions)
                await _raise_if_download_removed(session, dl.id)
            except Exception:
                # the queue stays usable while the worker runs, so the user may
                # have removed this download meanwhile (which also deletes the
                # payload, failing the import): their removal stands
                await _raise_if_download_removed(session, dl.id)
                raise
        except DownloadCancelled as cancelled:
            # `dl` still holds the pre-import status; writing anything here would
            # undo the removal. Files the import already placed stay in the
            # library unrecorded, as after any import that stops partway; a
            # rescan or a later grab of the chapter picks them up.
            _import_path_missing_counts.pop(dl.id, None)
            log.info("torrent import %d discarded: %s", dl.id, cancelled)
            return
        except FileNotFoundError as exc:
            # qBittorrent may finish downloading and then atomically move the
            # payload from its temporary directory to the category directory.
            # A move between discovery and hardlink/copy is transient: let the
            # next sync fetch the torrent's new content_path and retry.  Import is
            # idempotent because already-created destinations are not overwritten.
            misses = _import_path_missing_counts.get(dl.id, 0) + 1
            _import_path_missing_counts[dl.id] = misses
            if misses >= IMPORT_PATH_MISSING_LIMIT:
                _import_path_missing_counts.pop(dl.id, None)
                dl.status = DownloadStatus.FAILED
                dl.error = (f"content kept disappearing during import: {exc} — "
                            "check qBittorrent's temporary and category paths")[:500]
                log.exception("torrent import %d repeatedly lost its content path", dl.id)
            else:
                dl.status = DownloadStatus.DOWNLOADING
                dl.error = f"content moved during import; retrying: {exc}"[:500]
                log.info("torrent import %d content moved; retrying on next sync", dl.id)
            await session.commit()
            return
        except Exception as exc:
            log.exception("torrent import %d failed", dl.id)
            dl.status = DownloadStatus.FAILED
            dl.error = str(exc)[:500]
            await session.commit()
            return
        _import_path_missing_counts.pop(dl.id, None)
        imported = [
            (dest, candidates[match.id] if match is not None else None, volume)
            for dest, match, volume in placed
        ]
        for dest, chapter, _volume in imported:
            if chapter is not None:
                # Keep the origin of a file the import found already mapped.
                if not chapter.downloaded or chapter.file_path != str(dest):
                    chapter.file_path = str(dest)
                    chapter.file_source = dl.source_name or "nyaa"
                chapter.downloaded = True
            else:
                for chapter_id in coverage.get(str(dest), []):
                    ch = candidates[chapter_id]
                    if not ch.downloaded:
                        ch.downloaded = True
                        # Assign file_source after file_path resets provenance.
                        ch.file_path = str(dest)
                        ch.file_source = dl.source_name or "nyaa"
        dl.status = DownloadStatus.DONE
        dl.progress = 1.0
        dl.error = ""
        session.add(HistoryEvent(
            series_id=series.id, event="imported", source_name=dl.source_name or "nyaa",
            detail=f"{len(imported)} file(s) from {dl.title}",
        ))
        await session.commit()
    notifications.notify_import(values, series.id, f"{len(imported)} file(s) from torrent")
    _notify_kavita(values, series, "torrent import")


# ------------------------------------------------------------ monitor loop

def failed_grab_blocks(now: datetime, *, include_series: bool = False):
    """Filter for FAILED downloads that still keep the monitor from retrying
    their chapter on their source. The queue keeps these visible too, so a
    block never outlasts its entry in Activity."""
    return and_(
        Download.status == DownloadStatus.FAILED,
        *([] if include_series else [Download.chapter_id.isnot(None)]),
        Download.error != REMOVED_BY_USER,
        # stopped before the source was asked: not the source's failure
        *(~Download.error.startswith(prefix) for prefix in NOT_SOURCE_FAILURES),
        Download.updated_at >= now - FAILED_GRAB_RETRY_AFTER,
        or_(
            Download.transient_error == False,  # noqa: E712
            Download.updated_at >= now - TRANSIENT_GRAB_RETRY_AFTER,
        ),
    )


async def queue_source_fallback(
    session: AsyncSession, download_id: int, chapter_cache: ChapterListCache | None = None,
) -> str | None:
    """Fork: queue a failed download's chapter from the next linked source
    that has it (the failed source and any source blocked for the chapter
    are skipped). Returns the source it was queued from, or None."""
    failed = await session.get(Download, download_id, populate_existing=True)
    if failed is None or failed.status != DownloadStatus.FAILED or failed.chapter_id is None \
            or failed.series_id is None or failed.error == REMOVED_BY_USER:
        return None
    return await _queue_duplicate_fallback(
        session, failed.series_id, download_id, failed.error, chapter_cache,
    )


async def _queue_duplicate_fallback(
    session: AsyncSession, series_id: int, download_id: int, error: str,
    chapter_cache: ChapterListCache | None = None,
) -> str | None:
    # Share the monitor and refresh lock so automatic grabs cannot race the
    # fallback. The rejection is already committed before any provider calls.
    lock = await acquire_series_lock(series_id)
    try:
        failed = await session.get(Download, download_id, populate_existing=True)
        if failed is None or failed.status != DownloadStatus.FAILED or failed.error != error:
            return None
        failed_source, chapter_id = failed.source_name, failed.chapter_id
        series = await _load_series(session, series_id)
        if series is None:
            return None
        values = await registry.apply_settings(session)
        # The original attempt may have been explicitly requested.
        queued = await grab_missing_chapters(
            session, series, values, only_monitored=False, fallback_from=failed,
            chapter_cache=chapter_cache,
        )
        if not queued or chapter_id is None:
            return None
        # Fork: say where the chapter went, in History and the logs
        new_source = await session.scalar(
            select(Download.source_name).where(
                Download.chapter_id == chapter_id,
                Download.status.in_(ACTIVE_DOWNLOAD_STATUSES),
                Download.id > download_id,
            ).order_by(Download.id.desc()).limit(1)
        )
        if new_source:
            detail = (f"failed on {registry.display_name(failed_source)} "
                      f"→ queued from {registry.display_name(new_source)}")
            session.add(HistoryEvent(
                series_id=series_id, chapter_id=chapter_id, event="fallback",
                source_name=new_source, detail=detail,
            ))
            await session.commit()
            log.info("download %d: %s", download_id, detail)
        return new_source
    except Exception:
        await session.rollback()
        log.exception("could not queue fallback for direct download %d", download_id)
        return None
    finally:
        lock.release()


async def _claim_duplicate_fallback(
    session: AsyncSession, failed: Download, series: Series, chapter: Chapter,
    link: SeriesSourceLink,
) -> bool:
    # The API can change the queue, chapter, or source policy during reader
    # verification. Keep SQLite's write lock from this recheck through commit.
    still_failed = select(Download.id).where(
        Download.id == failed.id,
        Download.status == DownloadStatus.FAILED,
        Download.error == failed.error,
    ).exists()
    active = select(Download.id).where(
        Download.series_id == series.id,
        or_(Download.chapter_id == chapter.id, Download.chapter_id.is_(None)),
        Download.status.in_(ACTIVE_DOWNLOAD_STATUSES),
    ).exists()
    same_policy = select(Series.id).where(
        Series.id == series.id,
        Series.deletion_pending.is_(False),
        Series.source_priority == series.source_priority,
        Series.blocked_sources == series.blocked_sources,
        Series.preferred_groups == series.preferred_groups,
        Series.blocked_groups == series.blocked_groups,
    ).exists()
    same_link = select(SeriesSourceLink.id).where(
        SeriesSourceLink.series_id == series.id,
        SeriesSourceLink.source_name == link.source_name,
        SeriesSourceLink.external_id == link.external_id,
    ).exists()
    result = await session.execute(
        sa_update(Chapter)
        .where(Chapter.id == chapter.id, Chapter.series_id == series.id,
               ~Chapter.excluded, ~Chapter.downloaded,
               still_failed, ~active, same_policy, same_link)
        .values(excluded=Chapter.excluded)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 1:
        enabled = await settings_service.get(session, f"source_{link.source_name}_enabled")
        if enabled == "true":
            return True
    await session.rollback()
    return False


async def grab_missing_chapters(
    session: AsyncSession, series: Series, values: dict[str, str],
    only_monitored: bool = True,
    chapter_cache: ChapterListCache | None = None,
    exclude_numbers: set[float] | None = None,
    allowed_series_download_id: int | None = None,
    *,
    fallback_from: Download | None = None,
) -> int:
    """Queue missing monitored chapters from linked direct sources.

    This is used by both the scheduled monitor and the add-time refresh path,
    so a newly added series starts pulling available chapters as soon as its
    source links and chapter list have been created. `only_monitored=False`
    (explicit user-requested search) also grabs unmonitored missing chapters.
    A duplicate fallback is limited to the failed download's chapter.
    """
    if series.root_folder is None:
        # e.g. its root folder was deleted: the worker could only fail every
        # chapter queued for it
        log.warning("Not grabbing for %r: it has no root folder", series.title)
        return 0
    # with the library unmounted every chapter would look missing, and new
    # files would land on the bare mount point
    reason = await library_root_unavailable(session, series)
    if reason:
        log.warning("Not grabbing for %r: %s", series.title, reason)
        return 0
    result = await session.execute(
        select(Download.id, Download.chapter_id).where(
            Download.series_id == series.id,
            Download.status.in_(ACTIVE_DOWNLOAD_STATUSES),
        )
    )
    active_rows = result.all()
    active_chapters = {
        chapter_id for _, chapter_id in active_rows if chapter_id is not None
    }
    series_downloads = {
        download_id for download_id, chapter_id in active_rows if chapter_id is None
    }
    if series_downloads and series_downloads != {allowed_series_download_id}:
        # a series-level download (e.g. a Nyaa volume pack) is in flight — its
        # chapter coverage is unknown until it imports, so grabbing per-chapter
        # now would duplicate everything
        log.info("monitor: %r has a series-level download in flight; skipping grabs", series.title)
        return 0

    excluded = exclude_numbers or set()
    wanted = [
        c for c in series.chapters
        if not c.excluded
        and (c.monitored or not only_monitored)
        and not c.downloaded
        and c.id not in active_chapters
        and c.number not in excluded
        and (fallback_from is None or c.id == fallback_from.chapter_id)
    ]
    sources = registry.series_direct_sources(values, series)
    if fallback_from is not None:
        sources = [src for src in sources if src.name != fallback_from.source_name]
    source_order = [src.name for src in sources]
    upgrades = {
        number: chapter
        for number, chapter in upgrade_candidates(
            series, series.chapters, source_order, registry.DIRECT_SOURCES,
            skip_ids=active_chapters,
        ).items()
        if number not in excluded
    } if fallback_from is None else {}
    if not wanted and not upgrades:
        return 0

    # a chapter that recently failed on a source shouldn't be retried there —
    # fall through to the next source instead. Old failures expire (sources
    # fix broken chapters; transient failures expire within hours), and
    # neither user cancellations nor downloads stopped before the source was
    # asked (NOT_SOURCE_FAILURES) count.
    result = await session.execute(
        select(Download).where(
            Download.series_id == series.id,
            failed_grab_blocks(datetime.now(timezone.utc)),
        )
    )
    failed_grabs = defaultdict(list)
    for failure in result.scalars():
        failed_grabs[failure.chapter_id, failure.source_name].append(failure)

    def has_blocking_failure(ch: Chapter, release: SourceChapter) -> bool:
        for failure in failed_grabs.get((ch.id, release.source_name), ()):
            # An empty reader response before public access should not make a
            # newly unlocked release wait out the normal failure cooldown.
            failed_at = failure.updated_at
            if failed_at.tzinfo is None:
                failed_at = failed_at.replace(tzinfo=timezone.utc)
            if (
                release.public_since is not None
                and failed_at < release.public_since
                and failure.kind == DownloadKind.DIRECT
                and failure.payload == release.external_id
                and failure.error == f"{release.source_name} returned no pages for chapter {ch.number}"
            ):
                continue
            return True
        return False

    # fork (catalog, Batch 2): a catalog-controlled series grabs only releases
    # you confirmed, each for the chapter it is mapped to (a source numbering
    # one higher still serves the right chapter); a source without a
    # confirmed release for a chapter is skipped for it and the next one is
    # asked. Parts never stand in for a chapter. No catalog, no grabs: never
    # the legacy number matching. Other series: legacy matching, and a grab
    # the catalog disagrees with is noted in the series history.
    controlled = catalog_bridge.controlled(series)
    plan = None
    if controlled or catalog_bridge.enabled(values):
        try:
            plan = await catalog_bridge.load_plan(series)
        except catalog_bridge.CatalogUnavailable as exc:
            if controlled:
                log.warning("monitor: not grabbing for %r: catalog unavailable (%s)", series.title, exc)
                return 0
        if controlled and plan is None:
            log.warning("monitor: not grabbing for %r: it isn't in the catalog yet", series.title)
            return 0
    release_map = catalog_bridge.release_chapters(series, plan) if controlled else {}

    def number_of(source_name: str, sc: SourceChapter) -> float | None:
        if not controlled:
            return sc.number
        ch = release_map.get((source_name, str(sc.external_id)))
        return ch.number if ch is not None else None

    def note_disagreement(source_name: str, sc: SourceChapter, ch: Chapter) -> None:
        if controlled:
            return
        labels = catalog_bridge.disagreement(plan, source_name, sc.external_id, ch.number)
        if labels:
            session.add(HistoryEvent(
                series_id=series.id, chapter_id=ch.id, event="catalog_warning",
                source_name=source_name,
                detail=(f"grabbed {registry.display_name(source_name)}'s chapter {sc.number:g} as chapter "
                        f"{ch.number:g}, but the catalog says it is chapter {' or '.join(labels)}"),
            ))
            log.warning("catalog: %r chapter %g from %s: the catalog says it is chapter %s",
                        series.title, ch.number, source_name, " or ".join(labels))

    queued = 0
    upgrades_queued = 0
    blocked_groups = split_lines(series.blocked_groups)
    links = {sl.source_name: sl for sl in series.source_links}
    remaining = {c.number: c for c in wanted}
    # sources are walked best-first, so the first one offering a chapter is
    # the one to grab it from — for missing chapters and upgrades alike
    for src in sources:
        if not remaining and not upgrades:
            break
        link = links.get(src.name)
        if link is None:
            continue
        try:
            source_chapters = await _list_chapters_cached(
                src, link.external_id, chapter_cache, series
            )
        except SourceCoolingDown as exc:
            log.debug("monitor: %s list skipped for %r: %s", src.name, series.title, exc)
            continue
        except Exception as exc:
            log.warning("monitor: %s list failed for %r: %s", src.name, series.title, exc)
            continue
        if getattr(src, "requires_chapter_verification", False):
            candidates = []
            for sc in reversed(source_chapters):
                key = number_of(src.name, sc)
                ch = remaining.get(key) or upgrades.get(key)
                if ch is None or has_blocking_failure(ch, sc):
                    continue
                if key in remaining or is_upgrade(ch, src.name, source_order, blocked_groups):
                    # the source is asked about its own numbering
                    candidates.append((sc.external_id, sc.number))
            if not candidates:
                continue
            try:
                verified = await src.verify_chapters(candidates)
            except Exception as exc:
                if fallback_from is None:
                    raise
                _note_source_failure(src.name, exc)
                log.warning("fallback: %s verification failed for %r: %s",
                            src.name, series.title, type(exc).__name__)
                continue
            source_chapters = [sc for sc in source_chapters if (sc.external_id, sc.number) in verified]
        # A long source lookup can outlive a deferred delete of this series.
        if not await _series_accepts_downloads(session, series.id):
            break
        for sc in source_chapters:
            key = number_of(src.name, sc)
            if key is None:
                continue
            ch = remaining.get(key)
            if ch is not None:
                if has_blocking_failure(ch, sc):
                    continue
                if fallback_from is not None and not await _claim_duplicate_fallback(
                    session, fallback_from, series, ch, link,
                ):
                    return 0
                remaining.pop(key, None)
                await enqueue_direct(session, series, ch, src.name, sc.external_id, sc.url,
                                     commit=False, group=sc.group)
                note_disagreement(src.name, sc, ch)
                queued += 1
                continue
            ch = upgrades.get(key)
            if (
                ch is None
                or upgrades_queued >= UPGRADES_PER_PASS
                or has_blocking_failure(ch, sc)
                or not is_upgrade(ch, src.name, source_order, blocked_groups)
            ):
                continue
            upgrades.pop(key, None)
            await enqueue_direct(session, series, ch, src.name, sc.external_id, sc.url,
                                 commit=False, group=sc.group, upgrade=True)
            note_disagreement(src.name, sc, ch)
            queued += 1
            upgrades_queued += 1
        # Fork: save this source's grabs before asking the next source's
        # website for its chapter list. Left pending, the next query's
        # autoflush would hold SQLite's write lock through that (possibly
        # slow, Cloudflare-fronted) request and starve running downloads.
        if queued:
            await session.commit()
    if controlled and plan is not None and remaining and fallback_from is None:
        queued += await _grab_combined_parts(session, series, plan, remaining, sources, links,
                                             chapter_cache, has_blocking_failure)
    if upgrades_queued:
        log.info("monitor: queued %d upgrade(s) for %r", upgrades_queued, series.title)
    if queued:
        await session.commit()
    elif remaining:
        # e.g. only MangaDex is linked but its chapters are all external —
        # say so instead of failing silently
        log.info("monitor: no linked source serves any of the %d missing chapter(s) of %r",
                 len(remaining), series.title)
    return queued


async def _grab_combined_parts(session, series, plan, remaining, sources, links, chapter_cache,
                               has_blocking_failure) -> int:
    """Fork (catalog): chapters no source has whole, but one site has every
    part of (confirmed): queue one download that combines the parts into a
    single file. Sources are tried best-first; the parts must all still be
    listed. Sources that check each chapter's identity are skipped."""
    from ..catalog.acquisition import parts_payload

    by_uuid = {c.canonical_uuid: c for c in remaining.values() if c.canonical_uuid}
    wanted = [(ch, by_uuid[ch.uuid]) for ch in plan.chapters.values()
              if ch.part_sets and ch.uuid in by_uuid]
    if not wanted:
        return 0
    queued = 0
    for src in sources:
        if not wanted:
            break
        link = links.get(src.name)
        if link is None or getattr(src, "requires_chapter_verification", False):
            continue
        sets = [(planned, row, ps) for planned, row in wanted for ps in planned.part_sets
                if ps.provider == src.name and ps.external_series_id == link.external_id]
        if not sets:
            continue
        try:
            listed = {str(sc.external_id): sc for sc in
                      await _list_chapters_cached(src, link.external_id, chapter_cache, series)}
        except Exception as exc:  # noqa: BLE001 - the next source may have them
            log.debug("monitor: %s list failed for %r: %s", src.name, series.title, exc)
            continue
        for planned, row, ps in sets:
            if row.number not in remaining or not all(rid in listed for rid in ps.release_ids):
                continue
            if has_blocking_failure(row, listed[ps.release_ids[0]]):
                continue
            remaining.pop(row.number, None)
            await enqueue_direct(session, series, row, src.name, parts_payload(ps.release_ids),
                                 commit=False, group=listed[ps.release_ids[0]].group or "")
            queued += 1
        wanted = [(p_, r) for p_, r in wanted if r.number in remaining]
    if queued:
        log.info("monitor: queued %d chapter(s) of %r combined from parts", queued, series.title)
    return queued


def _merge_input_versions(
    chapters: list[Chapter], ownership: "ArchiveOwnership",
) -> dict[str, ArchiveVersion] | None:
    """Require a distinct physical archive owned by each chapter."""
    versions = {}
    for chapter in chapters:
        path = chapter.file_path
        version = ownership.versions.get(path)
        if version is None or ownership.owners.get(version[:2]) != {chapter.id}:
            return None
        versions[path] = version
    return versions


async def merge_complete_volumes(
    session: AsyncSession, series: Series, values: dict[str, str], force: bool = False,
) -> list[int]:
    """Pack each closed, fully downloaded volume's chapter files into one
    volume archive (see automation.mergeable_volumes). Returns the merged
    volume numbers. The chapter files are removed only after the database
    points at the archive. `force` runs it for a series that doesn't merge
    automatically (an explicit "merge now")."""
    if not (series.merge_volumes or force):
        return []
    folders = _series_folders(series)
    if not folders:
        return []
    busy = set((await session.execute(
        select(Download.chapter_id).where(
            Download.series_id == series.id,
            Download.chapter_id.isnot(None),
            Download.status.in_([
                DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
            ]),
        )
    )).scalars().all())
    from ..metadata_issues import detect_series_issues, load_archive_ownership, manual_archive_lock

    merged: list[int] = []
    if not mergeable_volumes(series, series.chapters, busy):
        return merged
    # Another series can map the same chapter archive. Packing can take a
    # long time, so it runs outside the global archive lock; ownership is
    # checked again under the lock before the merge is published.
    snapshot = await load_archive_ownership(session)
    for volume, members in mergeable_volumes(series, series.chapters, busy).items():
        originals = _merge_input_versions(members, snapshot)
        if originals is None:
            log.info("merge of %r volume %d skipped: a chapter file is shared or unavailable",
                     series.title, volume)
            continue
        dest = folders[0] / volume_filename(series_folder(series.title), volume)
        if dest.exists():
            log.warning("merge of %r volume %d skipped: %s already exists", series.title, volume, dest)
            continue
        # Pack under a hidden, non-media name that scans never adopt, named for
        # the volume so a retry replaces whatever an interrupted attempt left.
        staged = dest.with_name(f".mangarr-merge-{series.id}-{volume}.staged")
        localized_series = (
            series.provider_title
            if series.provider_title and series.title != series.provider_title
            else None
        )
        try:
            staged.unlink(missing_ok=True)
            try:
                await run_file_work(
                    merge_chapter_archives,
                    [(c.number, Path(c.file_path)) for c in members],
                    staged, series.title, volume,
                    series.description if volume == 1 else "",
                    localized_series=localized_series,
                )
            except Exception as exc:
                log.warning("merge of %r volume %d skipped: %s", series.title, volume, exc)
                continue
            async with manual_archive_lock:
                current = _merge_input_versions(members, await load_archive_ownership(session))
                if current != originals:
                    log.info("merge of %r volume %d discarded: an input archive changed",
                             series.title, volume)
                    continue
                try:
                    publish_new_file(staged, dest)
                except FileExistsError:
                    log.warning("merge of %r volume %d discarded: %s appeared meanwhile",
                                series.title, volume, dest)
                    continue
                cancelled = None
                try:
                    for chapter in members:
                        chapter.file_path = str(dest)
                        chapter.file_source = MERGED_FILE_SOURCE
                    session.add(HistoryEvent(
                        series_id=series.id, event="merged",
                        detail=f"Volume {volume}: {len(members)} chapter file(s) -> {dest.name}",
                    ))
                    # SQLite can finish a commit after the caller is cancelled.
                    # Hold the lock until the commit outcome is known.
                    commit = asyncio.create_task(session.commit())
                    while not commit.done():
                        try:
                            await asyncio.shield(commit)
                        except asyncio.CancelledError as exc:
                            cancelled = exc
                    commit.result()
                except Exception:
                    dest.unlink(missing_ok=True)
                    if cancelled is not None:
                        raise cancelled
                    raise
                for old, version in originals.items():
                    path = Path(old)
                    try:
                        if archive_version(path.stat()) == version:
                            path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        log.warning("could not remove merged chapter file %s: %s", old, exc)
                if cancelled is not None:
                    raise cancelled
        finally:
            staged.unlink(missing_ok=True)
        merged.append(volume)
    if merged:
        log.info("Merged volume(s) %s of %r", merged, series.title)
        # The chapter archives are gone; drop their warnings now rather than
        # listing repairs for missing files until the next scan.
        async with manual_archive_lock:
            await detect_series_issues(session, series)
            await session.commit()
    if merged:
        _notify_kavita(values, series, "volume merge")
    return merged


async def recover_interrupted_downloads() -> None:
    """Reconcile interrupted archive installs and put active downloads back in the queue."""
    from ..metadata_issues import manual_archive_lock

    async with manual_archive_lock, session_scope() as session:
        result = await session.execute(
            select(Download).where(
                Download.kind == DownloadKind.DIRECT,
                or_(Download.status == DownloadStatus.DOWNLOADING, Download.direct_install.is_not(None)),
            )
        )
        requeued = 0
        for dl in result.scalars():
            if dl.direct_install is not None:
                await _recover_direct_install(session, dl)
            if dl.status == DownloadStatus.DOWNLOADING:
                dl.status = DownloadStatus.QUEUED
                dl.progress = 0.0
                requeued += 1
        await session.commit()
        if requeued:
            log.info("Requeued %d direct download(s) interrupted by restart", requeued)


def _checked_within(series: Series, days: int) -> bool:
    checked = series.last_monitored_at
    if checked is None:
        return False
    if checked.tzinfo is None:  # SQLite returns naive datetimes
        checked = checked.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - checked < timedelta(days=days)


def _finished_series_policy(values: dict[str, str]) -> tuple[str, int]:
    mode = values.get("finished_series_mode", "slow")
    if mode not in FINISHED_SERIES_MODES:
        mode = "slow"
    try:
        days = max(1, int(values.get("finished_series_check_days", "7")))
    except ValueError:
        days = 7
    return mode, days


RECENT_WINDOWS = {"check_recent_week": 7, "check_recent_month": 30, "check_recent_year": 365}


async def recent_series_ids(session: AsyncSession, days: int) -> list[int]:
    """Fork: monitored series with a chapter released (MangaUpdates date) or
    imported within the last `days` days — the ones likely to have more."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    released = select(Chapter.series_id).where(Chapter.released_at >= cutoff)
    imported = select(HistoryEvent.series_id).where(
        HistoryEvent.event == "imported", HistoryEvent.created_at >= cutoff,
        HistoryEvent.series_id.is_not(None),
    )
    result = await session.execute(select(Series.id).where(
        Series.monitored.is_(True), Series.deletion_pending.is_(False),
        Series.id.in_(released.union(imported)),
    ))
    return [row[0] for row in result.all()]


def recent_check(task_id: str):
    """A System → Tasks entry that runs the new-chapter check for recently
    active series only."""
    days = RECENT_WINDOWS[task_id]

    async def run() -> None:
        from . import tracking

        monitor = tracking.runs.get("monitor")
        if monitor is not None and monitor.running:
            raise RuntimeError("Check for new chapters is already running; it covers these series")
        await monitor_all(released_within_days=days)

    return run


async def monitor_all(released_within_days: int | None = None) -> None:
    """Refresh monitored series and grab missing monitored chapters.
    `released_within_days` (fork, manual task) limits the pass to series
    with a release or import in that window."""
    async with session_scope() as session:
        if released_within_days is not None:
            series_ids = await recent_series_ids(session, released_within_days)
        else:
            result = await session.execute(select(Series.id).where(
                Series.monitored.is_(True), Series.deletion_pending.is_(False),
            ))
            series_ids = [row[0] for row in result.all()]

    scanned_ids = []
    pass_started = time.monotonic()
    for key in PASS_STATS:
        PASS_STATS[key] = 0
    for series_id in series_ids:
        lock = await try_acquire_series_lock(series_id)
        if lock is None:
            log.info("monitor: series %d is already refreshing; skipping this pass", series_id)
            continue
        try:
            try:
                async with session_scope() as session:
                    values = await registry.apply_settings(session)
                    series = await _load_series(session, series_id)
                    if series is None:
                        continue
                    finished_mode, check_days = _finished_series_policy(values)
                    if (
                        finished_mode == "slow"
                        and _checked_within(series, check_days)
                        and finished_and_complete(series, series.chapters)
                    ):
                        # finished and fully on disk: nothing new is expected,
                        # so look again only every few days
                        continue
                    if _metadata_is_stale(series):
                        try:
                            await refresh_series_metadata(session, series)
                        except Exception as exc:
                            log.warning("metadata refresh failed for series %d: %s", series_id, exc)
                            await session.rollback()
                    chapter_cache: ChapterListCache = {}
                    await link_sources(session, series, values, respect_backoff=True)
                    added = await update_chapters(
                        session, series, values, chapter_cache, preferred_first=True)
                    # adopt whatever is on disk before deciding what's missing, so
                    # files that appeared since the last pass aren't re-downloaded
                    if _folder_scan_needed(series, added):
                        try:
                            if await scan_series_folder(session, series, scan_issues=False):
                                scanned_ids.append(series_id)
                            _folder_scan_at[series_id] = time.monotonic()
                        except Exception as exc:
                            log.warning("library scan failed for series %d: %s", series_id, exc)
                    else:
                        PASS_STATS["scans_skipped"] += 1
                    await grab_missing_chapters(session, series, values,
                                                chapter_cache=chapter_cache)
                    if values.get("torrent_monitor_enabled") == "true":
                        await auto_grab_best_torrent(session, series, values, only_monitored=True)
                    try:
                        await merge_complete_volumes(session, series, values)
                    except Exception as exc:
                        log.warning("volume merge failed for series %d: %s", series_id, exc)
                        # the rollback expired the series; leave the pass's
                        # bookkeeping to the next one rather than reload it
                        await session.rollback()
                        continue
                    series.last_monitored_at = datetime.now(timezone.utc)
                    if (
                        finished_mode == "unmonitor"
                        and finished_and_complete(series, series.chapters)
                    ):
                        series.monitored = False
                        session.add(HistoryEvent(
                            series_id=series.id, event="unmonitored",
                            detail="series is finished and every monitored chapter is on disk",
                        ))
                        log.info("monitor: %r is finished and complete; unmonitored",
                                 series.title)
                    await session.commit()
            except Exception:
                # one broken series must not abort the whole monitor pass
                log.exception("monitor pass failed for series %d", series_id)
        finally:
            lock.release()
    # Fork: System → Performance
    LAST_PASS.update(
        series=len(series_ids), seconds=round(time.monotonic() - pass_started, 1),
        recent_days=released_within_days, at=datetime.now(timezone.utc), **PASS_STATS,
    )
    log.info(
        "monitor pass%s: %d series in %.0fs; %d checked their preferred source only "
        "(%d source list requests skipped), %d checked every source, %d folder scans skipped",
        f" (released within {released_within_days} days)" if released_within_days else "",
        len(series_ids), time.monotonic() - pass_started, PASS_STATS["series_partial"],
        PASS_STATS["queries_skipped"], PASS_STATS["series_full"], PASS_STATS["scans_skipped"],
    )
    await _scan_metadata_issues(scanned_ids)
