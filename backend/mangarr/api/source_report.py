"""Fork: System → Sources and the series page's per-source table."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .. import settings_service, source_report
from ..automation import split_names
from ..db import get_session
from ..models import HistoryEvent, Series
from ..sources import registry
from ..sources.suwayomi import PREFIX as SUWA_PREFIX, SuwayomiClient

router = APIRouter(tags=["sources"])


@router.get("/system/sources")
async def sources_report(session: AsyncSession = Depends(get_session)):
    values = await registry.apply_settings(session)
    stats = await source_report.system_report(session, values)
    from .. import placeholders

    return {
        "window_days": source_report.WINDOW.days,
        "streak": source_report.SERIES_FAILURE_STREAK,
        "sources": [asdict(s) for s in stats],
        # review M-30: confirmed placeholder images learned per source
        "placeholders": await placeholders.summary(session),
    }


@router.delete("/system/placeholders")
async def forget_placeholders(source: str | None = None, session: AsyncSession = Depends(get_session)):
    """Review M-30: forget learned placeholder images (one source, or all).
    Archives already in the library are not touched."""
    from .. import placeholders

    return {"forgotten": await placeholders.forget(session, source)}


@router.get("/series/{series_id}/source-report")
async def series_source_report(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await session.scalar(
        select(Series).where(Series.id == series_id).options(selectinload(Series.source_links))
    )
    if series is None:
        raise HTTPException(404, "Series not found")
    values = await registry.apply_settings(session)
    return {
        "window_days": source_report.WINDOW.days,
        "sources": await source_report.series_report(session, series, values),
    }


@router.post("/series/{series_id}/sources/{name}/unblock", status_code=204)
async def unblock_source(series_id: int, name: str, session: AsyncSession = Depends(get_session)):
    """Allow a source for one series again (e.g. after an automatic block)."""
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    blocked = split_names(series.blocked_sources)
    if name not in blocked:
        return
    series.blocked_sources = ",".join(n for n in blocked if n != name)
    source_report.note_unblocked(session, series_id, [name], "allowed again for this series")
    await session.commit()


async def _flaresolverr(url: str) -> dict:
    """Review M-36: reachable means FlareSolverr itself answered (its index
    reports "FlareSolverr is ready!"), not just any HTTP response."""
    if not url:
        return {"checked": True, "reachable": False, "detail": "No FlareSolverr URL set in Suwayomi"}
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            resp = await client.get(url.rstrip("/") + "/")
    except httpx.HTTPError as exc:
        # Suwayomi's address for it (e.g. http://flaresolverr:8191) may only
        # resolve inside Suwayomi's own Docker network
        return {"checked": True, "reachable": False,
                "detail": f"Mangarr can't reach it ({type(exc).__name__}); Suwayomi may still can"}
    try:
        message = str(resp.json().get("msg") or "")
    except (ValueError, AttributeError):
        message = ""
    if resp.status_code == 200 and "flaresolverr" in message.lower():
        return {"checked": True, "reachable": True, "detail": message}
    return {"checked": True, "reachable": False,
            "detail": f"Something answered (HTTP {resp.status_code}) but not FlareSolverr"}


@router.get("/suwayomi/health")
async def suwayomi_health(test: bool = False, session: AsyncSession = Depends(get_session)):
    """Server, FlareSolverr and the extension behind each Suwayomi source.
    Review M-35: while the integration is off nothing is contacted unless
    `test` asks for a connection check."""
    values = await settings_service.get_all(session)
    out = {
        "enabled": values.get("suwayomi_enabled") == "true",
        "url": values.get("suwayomi_url", ""),
        "reachable": False, "version": "", "error": "",
        "flaresolverr": {"enabled": None, "url": "", "checked": False, "reachable": False, "detail": ""},
        "sources": {},
    }
    if not out["url"]:
        out["error"] = "No Suwayomi URL set"
        return out
    if not out["enabled"] and not test:
        out["error"] = "Suwayomi is off"
        return out
    client = SuwayomiClient(out["url"], timeout=15)
    try:
        about = await client.about()
    except Exception as exc:  # noqa: BLE001 — shown to the user
        out["error"] = str(exc) or type(exc).__name__
        return out
    out["reachable"] = True
    out["version"] = f"{about.get('name', 'Suwayomi')} {about.get('version', '')}".strip()

    async def settings():
        data = await client.gql("{ settings { flareSolverrEnabled flareSolverrUrl } }")
        return data.get("settings") or {}

    sources, extensions, flare = await asyncio.gather(
        client.sources(), client.extensions(), settings(), return_exceptions=True,
    )
    if isinstance(flare, dict):
        enabled = bool(flare.get("flareSolverrEnabled"))
        url = flare.get("flareSolverrUrl") or ""
        out["flaresolverr"] = {"enabled": enabled, "url": url,
                               **(await _flaresolverr(url) if enabled else
                                  {"checked": False, "reachable": False, "detail": "Off in Suwayomi"})}
    else:
        out["flaresolverr"]["detail"] = "Suwayomi didn't report its FlareSolverr settings"
    by_pkg = {}
    if isinstance(extensions, list):
        by_pkg = {ext.get("pkgName"): ext for ext in extensions}
    if isinstance(sources, list):
        for src in sources:
            ext = by_pkg.get((src.get("extension") or {}).get("pkgName"), {})
            out["sources"][f"{SUWA_PREFIX}{src.get('id')}"] = {
                "extension": ext.get("name") or (src.get("extension") or {}).get("name", ""),
                "version": ext.get("versionName", ""),
                "has_update": bool(ext.get("hasUpdate")),
                "obsolete": bool(ext.get("isObsolete")),
            }
    return out


# ------------------------------------------------------------ match check

@router.get("/system/match-check")
async def match_check_list(session: AsyncSession = Depends(get_session)):
    """Fork: series that are probably matched to the wrong metadata entry."""
    from .. import match_check

    return {"suspects": [asdict(s) for s in await match_check.find_suspects(session)]}


@router.post("/series/{series_id}/match-confirm", status_code=204)
async def confirm_match(series_id: int, session: AsyncSession = Depends(get_session)):
    """Fork: "Match is right" — stop warning about this series' current entry."""
    from .. import match_check

    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    series.match_confirmed = match_check.match_key(series)
    session.add(HistoryEvent(series_id=series_id, event="match_confirmed",
                             detail=series.match_confirmed))
    await session.commit()
    # fork (catalog): "match is right" makes the current entry a manual fact
    from .. import catalog_bridge

    if catalog_bridge.enabled(await settings_service.get_all(session)) and series.match_confirmed:
        namespace, _, value = series.match_confirmed.partition(":")
        catalog_bridge.identity_decision(series, namespace, value, action="confirm-match")


# ------------------------------------------------------------ identity

@router.get("/system/identity")
async def identity_status(session: AsyncSession = Depends(get_session)):
    """Fork: progress of the automatic identity check and how many series are
    in each state ("" = not checked yet)."""
    from sqlalchemy import func, select

    from .. import catalog_identity

    rows = (await session.execute(
        select(Series.identity_state, Series.mangaupdates_id.is_(None), func.count())
        .where(Series.deletion_pending.is_(False))
        .group_by(Series.identity_state, Series.mangaupdates_id.is_(None))
    )).all()
    counts: dict[str, int] = {}
    for state, no_mangaupdates, count in rows:
        # the check works from the MangaUpdates ID, so a series without one
        # can't be checked; counting it as "not checked yet" never clears
        key = state or ("no_mangaupdates" if no_mangaupdates else "unchecked")
        counts[key] = counts.get(key, 0) + count
    return {"progress": catalog_identity.progress(), "counts": counts}


@router.post("/system/identity/check", status_code=202)
async def identity_check(series_id: int | None = None):
    """Fork: check identities now — every series that is due, or one series."""
    import asyncio

    from .. import catalog_identity
    from ..jobs import tracking

    if series_id is None:
        started = tracking.start_manual("identity_check")
    else:
        asyncio.get_running_loop().create_task(
            catalog_identity.check_pending(force_ids=[series_id]))
        started = True
    return {"started": started}
