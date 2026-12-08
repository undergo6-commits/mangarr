"""Fork: identify each series once, automatically (architecture redesign).

Mangarr's metadata match is a MangaUpdates (or AniList) entry, found by a
title search when the series was added — the step that put "Parasite" and
"Past Life Regressor" on the wrong manga. This module checks that match
against two independent pieces of evidence, without searching by title:

- MangaBaka, which maps the MangaUpdates ID to its catalog record (and from
  there to AniList, MyAnimeList and others), plus every name the series goes
  by; and
- Kavita, whose own metadata match (Kavita+, via MangaBaka) is read from
  /api/Series/match-info for the series' folder.

The result is stored on the series (identity_state, identity_key = the entry
checked, identity_detail = JSON evidence) so normal refreshes never repeat it;
it is checked again only when the entry changes or the evidence is old.
Nothing here changes a series' metadata match: a disagreement is reported in
System → Needs Attention, where Fix Match resolves it.

States:
  confirmed   the entry is backed by the evidence (or confirmed by the user)
  conflict    Kavita matched the folder to a different catalog record
  review      MangaBaka lists more than one record for the entry
  unverified  no independent evidence (not in MangaBaka, no Kavita match)
  ""          not checked yet

Works without Kavita (MangaBaka alone can confirm) and without MangaBaka
reachable (the series stays unchecked until it is).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)

API = "https://api.mangabaka.org"
# MangaBaka allows 180 uncached requests a minute per IP (30 for searches,
# which this module never uses); stay at half of that.
REQUEST_INTERVAL = 0.7
RECHECK_AFTER = timedelta(days=30)
# bumped when the rules or evidence change, so earlier results are redone
# (2: Kavita series found inside per-source root folders)
RULES_VERSION = 4  # 4: chapter overshoot with matching names is a note; 3: current count, folder leaf, problems saved
BATCH_LIMIT = 300  # series per scheduled run

CONFIRMED, CONFLICT, REVIEW, UNVERIFIED = "confirmed", "conflict", "review", "unverified"
ATTENTION = (CONFLICT, REVIEW)


# --------------------------------------------------------------- MangaBaka

_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def to_base36(value: int) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("expected a positive MangaUpdates ID")
    out = ""
    while value:
        value, digit = divmod(value, 36)
        out = _B36[digit] + out
    return out


def from_base36(value) -> int | None:
    """MangaBaka stores MangaUpdates IDs as their base-36 URL slug."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None  # missing (None) must not read as the word "none"
    text = value.strip().lower()
    if not text.isalnum():
        return None
    try:
        return int(text, 36) or None
    except ValueError:
        return None


class CatalogUnavailable(RuntimeError):
    """MangaBaka couldn't be asked (down, rate limited, bad answer)."""


class MangaBaka:
    """Read-only, rate-limited client with a per-instance cache."""

    def __init__(self, client: httpx.AsyncClient | None = None,
                 interval: float = REQUEST_INTERVAL) -> None:
        self._own = client is None
        self.client = client or httpx.AsyncClient(
            timeout=20, headers={"User-Agent": "Mangarr (+https://github.com/undergo6-commits/mangarr)"},
        )
        self.interval = interval
        self._lock = asyncio.Lock()
        self._next = 0.0
        self._cache: dict[str, dict] = {}
        self.limited = False

    async def close(self) -> None:
        if self._own:
            await self.client.aclose()

    async def _get(self, path: str) -> dict:
        async with self._lock:
            if path in self._cache:
                return self._cache[path]
            if self.limited:
                raise CatalogUnavailable("rate limited")
            await asyncio.sleep(max(0.0, self._next - time.monotonic()))
            try:
                resp = await self.client.get(API + path, follow_redirects=False)
            except httpx.HTTPError as exc:
                raise CatalogUnavailable(type(exc).__name__) from None
            finally:
                self._next = time.monotonic() + self.interval
            if resp.status_code == 429:
                self.limited = True
                raise CatalogUnavailable("rate limited")
            if resp.status_code == 404:
                data: dict = {}
            elif resp.status_code != 200:
                raise CatalogUnavailable(f"HTTP {resp.status_code}")
            else:
                try:
                    data = resp.json().get("data")
                except (ValueError, AttributeError):
                    raise CatalogUnavailable("bad response") from None
                if not isinstance(data, dict):
                    raise CatalogUnavailable("bad response")
            if len(self._cache) >= 512:
                self._cache.pop(next(iter(self._cache)))
            self._cache[path] = data
            return data

    async def ids_for_mangaupdates(self, mangaupdates_id: int) -> list[int]:
        """MangaBaka records that carry this MangaUpdates ID (normally one)."""
        data = await self._get(f"/v1/source/manga-updates/{to_base36(mangaupdates_id)}")
        rows = data.get("series") if isinstance(data, dict) else None
        return sorted({int(r["id"]) for r in rows or [] if isinstance(r, dict)
                       and isinstance(r.get("id"), int) and r["id"] > 0})

    async def record(self, mangabaka_id: int) -> dict | None:
        """The active record, following MangaBaka's own merges."""
        seen: set[int] = set()
        current = mangabaka_id
        for _ in range(5):
            if current in seen:
                return None
            seen.add(current)
            data = await self._get(f"/v1/series/{current}")
            if not data:
                return None
            if data.get("state") == "merged" and isinstance(data.get("merged_with"), int):
                current = data["merged_with"]
                continue
            return data if data.get("state", "active") == "active" else None
        return None


class LocalMangaBaka:
    """Same lookups as MangaBaka, answered from the imported nightly
    snapshot (Settings -> Catalog): no requests, no rate limit."""

    limited = False

    def __init__(self, reader) -> None:
        self.reader = reader

    async def close(self) -> None:
        return None

    async def ids_for_mangaupdates(self, mangaupdates_id: int) -> list[int]:
        try:
            return await asyncio.to_thread(self.reader.ids_for, "mangaupdates", mangaupdates_id)
        except Exception as exc:  # noqa: BLE001 — a broken file behaves like an outage
            raise CatalogUnavailable(f"local snapshot: {exc}") from None

    async def record(self, mangabaka_id: int) -> dict | None:
        try:
            return await asyncio.to_thread(self.reader.record, mangabaka_id)
        except Exception as exc:  # noqa: BLE001
            raise CatalogUnavailable(f"local snapshot: {exc}") from None


def catalog_client():
    """The local snapshot when one is imported, otherwise the API."""
    try:
        from .catalog.service import get_catalog

        reader = get_catalog().snapshot
        if reader.available():
            return LocalMangaBaka(reader)
    except Exception as exc:  # noqa: BLE001 — fall back to the API
        log.info("local MangaBaka snapshot unavailable (%s); using the API", exc)
    return MangaBaka()


def record_summary(record: dict | None) -> dict:
    """The parts of a MangaBaka record worth keeping as evidence."""
    if not record:
        return {}
    source = record.get("source") or {}
    mu = (source.get("manga_updates") or {}).get("id") if isinstance(source, dict) else None
    al = (source.get("anilist") or {}).get("id") if isinstance(source, dict) else None
    return {
        "id": record.get("id"),
        "title": record.get("title") or "",
        "type": record.get("type") or "",
        "year": record.get("year"),
        "status": record.get("status") or "",
        "total_chapters": record.get("total_chapters"),
        "final_volume": record.get("final_volume"),
        "mangaupdates_id": from_base36(mu),
        "anilist_id": al if isinstance(al, int) else None,
        "titles": record_titles(record)[:40],
        "english_publishers": [
            p.get("name") for p in record.get("publishers") or []
            if isinstance(p, dict) and (p.get("type") == "English" or p.get("language") == "en")
            and p.get("name")
        ][:10],
    }


def record_titles(record: dict) -> list[str]:
    titles = [record.get("title"), record.get("native_title"), record.get("romanized_title")]
    secondary = record.get("secondary_titles") or {}
    groups = secondary.values() if isinstance(secondary, dict) else [secondary]
    for group in groups:
        for item in group or []:
            titles.append(item.get("title") if isinstance(item, dict) else item)
    seen, out = set(), []
    for title in titles:
        if isinstance(title, str) and title.strip() and title.strip().casefold() not in seen:
            seen.add(title.strip().casefold())
            out.append(title.strip())
    return out


# --------------------------------------------------------------- decision

def decide(*, catalog_ids: list[int] | None, kavita_catalog_id: int | None,
           user_confirmed: bool, problems: list[str] | None = None) -> tuple[str, str]:
    """(state, reason). `catalog_ids` None = MangaBaka not asked (down);
    `kavita_catalog_id` None = no Kavita match for the folder; `problems` are
    Match Check's reasons (files that don't fit the entry). MangaBaka knowing
    the entry proves it exists, not that it's the manga in the folder, so
    without Kavita's agreement it confirms only when nothing looks wrong."""
    if catalog_ids is not None and len(catalog_ids) > 1:
        return REVIEW, "MangaBaka lists more than one record for this MangaUpdates entry"
    ours = catalog_ids[0] if catalog_ids else None
    if ours and kavita_catalog_id and ours != kavita_catalog_id:
        if user_confirmed:
            return CONFIRMED, "Confirmed by you (Kavita matched the folder differently)"
        return CONFLICT, "Kavita matched this folder to a different series"
    if ours and kavita_catalog_id == ours:
        return CONFIRMED, "MangaBaka and Kavita agree"
    if user_confirmed:
        return CONFIRMED, "Confirmed by you"
    if ours and problems:
        return UNVERIFIED, "In MangaBaka, but the files don't fit the entry"
    if ours:
        return CONFIRMED, "Found in MangaBaka by its MangaUpdates ID; the files fit"
    if kavita_catalog_id:
        return UNVERIFIED, "Not in MangaBaka; Kavita has its own match"
    return UNVERIFIED, "No independent evidence (not in MangaBaka, no Kavita match)"


def detail_of(series) -> dict:
    try:
        data = json.loads(getattr(series, "identity_detail", "") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def identity_reason_text(detail: dict) -> str:
    """The reason, with the specific problems when there are any."""
    reason = detail.get("reason", "") or ""
    found = [p for key in ("problems", "notes") for p in detail.get(key) or []
             if isinstance(p, str) and p]
    return f"{reason}: {'; '.join(found)}" if reason and found else reason


def extra_titles(series) -> list[str]:
    """MangaBaka's names for the series, used when linking download sources."""
    if getattr(series, "identity_state", "") != CONFIRMED:
        return []
    return list((detail_of(series).get("catalog") or {}).get("titles") or [])


def needs_check(series, now: datetime | None = None) -> bool:
    from .match_check import match_key

    key = match_key(series)
    if not key or not key.startswith("mangaupdates:"):
        return False
    if series.identity_key != key or not series.identity_state:
        return True
    version = detail_of(series).get("v")
    if version != RULES_VERSION:
        # v4 only turns unverified series into confirmed ones, so series
        # already confirmed under v3 stay as they are
        if not (version == 3 and series.identity_state == CONFIRMED):
            return True
    checked = series.identity_checked_at
    if checked is None:
        return True
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - checked > RECHECK_AFTER


# --------------------------------------------------------------- Kavita

def folder_candidates(values: dict, series, library) -> list[str]:
    """Kavita paths where the series folder may be. A root folder can be a
    Kavita library folder itself (/media/smanga ↔ Z:\\SManga) or a folder
    inside one (/media/suwayomi/Asura Scans (EN) inside Z:\\Suwayomi\\mangas),
    so both layouts are tried, explicit Kavita paths first."""
    from pathlib import PurePosixPath

    from . import kavita as kv

    root = series.root_folder
    folder = series.folder_name or ""
    out: list[str] = []
    mapped = kv.kavita_series_folder(values, root.id, root.path, folder, library)
    if mapped:
        out.append(mapped)
    root_name = PurePosixPath(root.path.replace("\\", "/")).name
    for base in (library.folders if library else []):
        base = base.replace("\\", "/").rstrip("/")
        out.append(f"{base}/{root_name}/{folder}")
        out.append(f"{base}/{folder}")
    return list(dict.fromkeys(p for p in out if p))


def folder_matches(kavita_path: str, series) -> bool:
    """Kavita's folder for a series is this series' folder: the same folder
    name, inside a folder named like the series' root folder ("Asura Scans
    (EN)", "SManga"). Compared case-insensitively on the last two parts only,
    since Kavita and Mangarr mount the share at different absolute paths."""
    from .kavita import _path_parts

    parts = _path_parts(kavita_path or "")
    root_parts = _path_parts(series.root_folder.path or "")
    folder = (series.folder_name or "").lower()
    if len(parts) < 2 or not root_parts or not folder:
        return False
    return parts[-1] == folder and parts[-2] == root_parts[-1]


async def _kavita_folder(kavita, kavita_id: int) -> str:
    try:
        data = (await kavita._request("GET", f"/api/Series/{kavita_id}")).json()
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    return data.get("folderPath") or data.get("lowestFolderPath") or ""


async def kavita_match(kavita, values: dict, series, libraries, remembered: int | None = None) -> dict | None:
    """Kavita's own metadata match for the series' folder: {series_id,
    mangabaka_id}, or None (no Kavita series for the folder).

    The Kavita series is found by its folder path; failing that, the Kavita
    series id Mangarr already remembers from scans (`remembered`) or Kavita's
    title search is used, but only if Kavita's folder for it is this series'
    folder — a title alone could be another series."""
    from . import kavita as kv

    root = series.root_folder
    if root is None or not series.folder_name:
        return None
    library_id = await kv.resolve_library_id(kavita, values, root.id, root.path, libraries)
    if not library_id:
        return None
    library = next((lib for lib in libraries if lib.id == library_id), None)
    kavita_id = None
    for path in folder_candidates(values, series, library):
        kavita_id = await kavita.find_series_by_folder(library_id, path)
        if kavita_id:
            break
    if not kavita_id:
        candidate = remembered or await kavita.find_series_id(
            library_id, [series.folder_name, series.title])
        if candidate and folder_matches(await _kavita_folder(kavita, candidate), series):
            kavita_id = candidate
    if not kavita_id:
        return None
    try:
        resp = await kavita._request("GET", "/api/Series/match-info", params={"seriesId": kavita_id})
        data = resp.json() if resp.content else {}
    except Exception as exc:  # noqa: BLE001 — Kavita+ missing or older Kavita
        log.debug("Kavita match-info unavailable for %s: %s", kavita_id, exc)
        return {"series_id": kavita_id, "mangabaka_id": None}
    mb = data.get("mangaBakaId") if isinstance(data, dict) and data.get("hasMatch") else None
    return {"series_id": kavita_id,
            "mangabaka_id": mb if isinstance(mb, int) and mb > 0 else None}


# --------------------------------------------------------------- check

async def check_series(session, series, catalog: MangaBaka, kavita=None,
                       values: dict | None = None, libraries=None) -> str:
    """Check one series and store the result (caller commits). Returns the
    state; raises CatalogUnavailable when MangaBaka can't be asked, leaving
    the series as it was so it's tried again later."""
    from . import match_check
    from .match_check import match_key

    key = match_key(series)
    catalog_ids = await catalog.ids_for_mangaupdates(series.mangaupdates_id)
    ours = await catalog.record(catalog_ids[0]) if len(catalog_ids) == 1 else None
    kav = None
    if kavita is not None and values is not None:
        from .models import KavitaSync

        sync = await session.get(KavitaSync, series.id)
        try:
            kav = await kavita_match(kavita, values, series, libraries or [],
                                     sync.kavita_series_id if sync else None)
        except Exception as exc:  # noqa: BLE001 — Kavita is optional evidence
            log.info("Kavita lookup failed for %r: %s", series.title, exc)
    kavita_catalog_id = (kav or {}).get("mangabaka_id")
    theirs = None
    if kavita_catalog_id and kavita_catalog_id not in catalog_ids:
        theirs = await catalog.record(kavita_catalog_id)
    detail = {
        "catalog": record_summary(ours),
        "catalog_ids": catalog_ids,
        "kavita": {**(kav or {}), "record": record_summary(theirs)} if kav else None,
    }
    # Match Check with MangaBaka's names for the entry counted as its names
    series.identity_detail = json.dumps(detail)
    problems, notes = await _match_problems(session, series)
    state, reason = decide(
        catalog_ids=catalog_ids, kavita_catalog_id=kavita_catalog_id,
        user_confirmed=match_check.user_confirmed(series),
        problems=problems,
    )
    series.identity_state = state
    series.identity_key = key
    series.identity_checked_at = datetime.now(timezone.utc)
    series.mangabaka_id = (ours or {}).get("id") if state == CONFIRMED else None
    series.identity_detail = json.dumps({"v": RULES_VERSION, "reason": reason,
                                         "problems": problems, "notes": notes, **detail})
    return state


async def _match_problems(session, series) -> tuple[list[str], list[str]]:
    from sqlalchemy import func, select

    from . import match_check
    from .jobs.tasks import ORIGIN_MISSING
    from .models import Chapter, SeriesSourceLink

    highest = await session.scalar(select(func.max(Chapter.number)).where(
        Chapter.series_id == series.id, Chapter.downloaded == True,  # noqa: E712
        Chapter.excluded == False,  # noqa: E712
    ))
    links = (await session.execute(
        select(SeriesSourceLink.source_name, SeriesSourceLink.external_title)
        .where(SeriesSourceLink.series_id == series.id)
    )).all()
    name, label = (await match_check.origin_lookup(session)).get(series.root_folder_id, ("", ""))
    return match_check.check_with_notes(
        series, highest, [tuple(row) for row in links],
        name, label, series.id in ORIGIN_MISSING, include_identity=False)


_progress: dict = {"running": False, "checked": 0, "total": 0, "error": ""}


def progress() -> dict:
    return dict(_progress)


async def check_pending(limit: int = BATCH_LIMIT, force_ids: list[int] | None = None) -> dict:
    """Check series that were never checked, whose entry changed, or whose
    evidence is old. Short transactions: one series at a time, network
    requests outside any write."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from . import kavita as kv, settings_service
    from .db import session_scope
    from .models import Series

    if _progress["running"]:
        return progress()
    _progress.update(running=True, checked=0, total=0, error="")
    catalog = catalog_client()
    kavita = None
    try:
        async with session_scope() as session:
            values = await settings_service.get_all(session)
            rows = (await session.scalars(
                select(Series).where(Series.mangaupdates_id.is_not(None),
                                     Series.deletion_pending.is_(False))
            )).all()
            due = [s.id for s in rows if (force_ids is None and needs_check(s))
                   or (force_ids is not None and s.id in force_ids)][:limit]
        _progress["total"] = len(due)
        libraries = []
        if kv.is_configured(values):
            kavita = kv.KavitaClient(values["kavita_url"], values["kavita_api_key"])
            try:
                libraries = await kavita.libraries()
            except Exception as exc:  # noqa: BLE001
                log.info("identity check: Kavita unavailable (%s); MangaBaka only", exc)
                await kavita.close()
                kavita = None
        for series_id in due:
            async with session_scope() as session:
                series = await session.scalar(
                    select(Series).where(Series.id == series_id)
                    .options(selectinload(Series.root_folder))
                )
                if series is None:
                    continue
                try:
                    await check_series(session, series, catalog, kavita, values, libraries)
                except CatalogUnavailable as exc:
                    _progress["error"] = f"MangaBaka unavailable ({exc}); will retry later"
                    log.warning("identity check stopped: MangaBaka %s", exc)
                    break
                await session.commit()
            _progress["checked"] += 1
    finally:
        await catalog.close()
        if kavita is not None:
            await kavita.close()
        _progress["running"] = False
    log.info("identity check: %d of %d series checked", _progress["checked"], _progress["total"])
    return progress()
