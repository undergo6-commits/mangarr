"""Fork: Settings → Suwayomi — connection, extensions, and which Suwayomi
sources Mangarr uses."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from ..db import get_session, session_scope
from ..sources import registry
from ..sources.suwayomi import SourceInfo, SuwayomiClient, SuwayomiError, registered

log = logging.getLogger(__name__)
router = APIRouter(prefix="/suwayomi", tags=["suwayomi"])

# result of the last extension update check (scheduled every few hours)
_updates: dict = {"checked_at": None, "extensions": [], "error": ""}


class StatusOut(BaseModel):
    enabled: bool
    url: str
    reachable: bool
    version: str
    error: str


class ExtensionOut(BaseModel):
    pkg_name: str
    name: str
    lang: str
    version: str
    installed: bool
    has_update: bool
    obsolete: bool
    icon_url: str


class ExtensionActionIn(BaseModel):
    pkg_names: list[str]
    action: str  # install | update | uninstall


class SuwaSourceOut(BaseModel):
    id: str
    name: str
    lang: str
    extension: str
    selected: bool
    mangarr_name: str


class SourcesIn(BaseModel):
    ids: list[str]


class UpdatesOut(BaseModel):
    checked_at: datetime | None
    count: int
    names: list[str]
    error: str


async def _client(session: AsyncSession) -> tuple[SuwayomiClient, dict[str, str]]:
    values = await settings_service.get_all(session)
    if not values.get("suwayomi_url"):
        raise HTTPException(409, "Set the Suwayomi URL first")
    return SuwayomiClient(values["suwayomi_url"]), values


def _ext_out(client: SuwayomiClient, ext: dict) -> ExtensionOut:
    return ExtensionOut(
        pkg_name=ext.get("pkgName", ""), name=ext.get("name", ""), lang=ext.get("lang", ""),
        version=ext.get("versionName", ""), installed=bool(ext.get("isInstalled")),
        has_update=bool(ext.get("hasUpdate")), obsolete=bool(ext.get("isObsolete")),
        icon_url=client.absolute(ext.get("iconUrl") or ""),
    )


@router.get("/status", response_model=StatusOut)
async def status(url: str | None = None, session: AsyncSession = Depends(get_session)):
    """Connection check; `url` tests an unsaved address from the form."""
    values = await settings_service.get_all(session)
    target = (url or values.get("suwayomi_url") or "").strip()
    out = StatusOut(enabled=values.get("suwayomi_enabled") == "true", url=target,
                    reachable=False, version="", error="")
    if not target:
        out.error = "No Suwayomi URL set"
        return out
    try:
        about = await SuwayomiClient(target, timeout=15).about()
        out.reachable = True
        out.version = f"{about.get('name', 'Suwayomi')} {about.get('version', '')}".strip()
    except Exception as exc:  # noqa: BLE001 — shown to the user
        out.error = str(exc) or type(exc).__name__
    return out


@router.get("/extensions", response_model=list[ExtensionOut])
async def list_extensions(
    refresh: bool = Query(False), lang: str = Query("en"),
    session: AsyncSession = Depends(get_session),
):
    client, _ = await _client(session)
    try:
        exts = await client.extensions(refresh=refresh)
    except (SuwayomiError, Exception) as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach Suwayomi: {exc}") from exc
    langs = {lang, "all", "multi"} if lang else None
    out = [_ext_out(client, e) for e in exts if langs is None or e.get("lang") in langs or e.get("isInstalled")]
    return sorted(out, key=lambda e: (not e.installed, e.name.lower()))


@router.post("/extensions", response_model=list[ExtensionOut])
async def change_extensions(body: ExtensionActionIn, session: AsyncSession = Depends(get_session)):
    client, _ = await _client(session)
    try:
        await client.set_extensions(body.pkg_names, body.action)
        exts = await client.extensions()
    except ValueError:
        raise HTTPException(422, "action must be install, update or uninstall") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Suwayomi: {exc}") from exc
    if body.action == "update":
        await check_updates()
    return [_ext_out(client, e) for e in exts if e.get("isInstalled")]


@router.get("/sources", response_model=list[SuwaSourceOut])
async def list_sources(session: AsyncSession = Depends(get_session)):
    client, values = await _client(session)
    try:
        nodes = await client.sources()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach Suwayomi: {exc}") from exc
    selected = {s["id"] for s in json.loads(values.get("suwayomi_sources") or "[]") if isinstance(s, dict)}
    out = []
    for node in nodes:
        sid = str(node.get("id"))
        if sid == "0":
            continue  # Suwayomi's built-in "Local source"
        info = SourceInfo(sid, node.get("displayName") or node.get("name") or sid, node.get("lang") or "")
        out.append(SuwaSourceOut(
            id=sid, name=node.get("displayName") or node.get("name") or sid, lang=node.get("lang") or "",
            extension=(node.get("extension") or {}).get("name") or "",
            selected=sid in selected, mangarr_name=info.mangarr_name,
        ))
    return sorted(out, key=lambda s: (not s.selected, s.name.lower()))


@router.put("/sources", response_model=list[SuwaSourceOut])
async def set_sources(body: SourcesIn, session: AsyncSession = Depends(get_session)):
    """Choose which Suwayomi sources Mangarr uses. New ones are enabled and
    appended to the end of the source priority list."""
    client, values = await _client(session)
    try:
        nodes = {str(n.get("id")): n for n in await client.sources()}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Could not reach Suwayomi: {exc}") from exc
    unknown = [sid for sid in body.ids if sid not in nodes]
    if unknown:
        raise HTTPException(422, f"Unknown Suwayomi source id(s): {', '.join(unknown)}")
    chosen = [
        {"id": sid, "name": nodes[sid].get("displayName") or nodes[sid].get("name") or sid,
         "lang": nodes[sid].get("lang") or ""}
        for sid in dict.fromkeys(body.ids)
    ]
    priority = [p for p in values["source_priority"].split(",") if p.strip()]
    for item in chosen:
        name = SourceInfo(item["id"], item["name"]).mangarr_name
        if name not in priority:
            priority.append(name)
    await settings_service.set_many(session, {
        "suwayomi_sources": json.dumps(chosen),
        "source_priority": ",".join(priority),
    })
    await registry.apply_settings(session)
    return await list_sources(session)


@router.get("/labels", response_model=dict[str, str])
async def source_labels():
    """Display names for the registered Suwayomi sources (the UI merges them
    into its built-in source labels)."""
    return {name: src.info.label for name, src in registered().items()}


@router.get("/updates", response_model=UpdatesOut)
async def get_updates():
    exts = _updates["extensions"]
    return UpdatesOut(checked_at=_updates["checked_at"], count=len(exts),
                      names=[e.get("name", "") for e in exts], error=_updates["error"])


@router.post("/updates/check", response_model=UpdatesOut)
async def recheck_updates():
    await check_updates()
    return await get_updates()


@router.post("/updates/apply", response_model=UpdatesOut)
async def apply_updates(session: AsyncSession = Depends(get_session)):
    client, _ = await _client(session)
    names = [e["pkgName"] for e in _updates["extensions"] if e.get("pkgName")]
    try:
        await client.set_extensions(names, "update")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Suwayomi: {exc}") from exc
    log.info("updated %d Suwayomi extension(s): %s", len(names), ", ".join(names))
    await check_updates()
    return await get_updates()


async def check_updates() -> None:
    """Scheduled: refresh the extension list from the store and remember which
    installed extensions have updates (shown as a banner)."""
    async with session_scope() as session:
        values = await settings_service.get_all(session)
    if values.get("suwayomi_enabled") != "true" or not values.get("suwayomi_url"):
        _updates.update(checked_at=None, extensions=[], error="")
        return
    client = SuwayomiClient(values["suwayomi_url"])
    try:
        exts = await client.extensions(refresh=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("Suwayomi extension update check failed: %s", exc)
        _updates.update(error=str(exc), checked_at=datetime.now(timezone.utc))
        return
    _updates.update(
        extensions=[e for e in exts if e.get("isInstalled") and e.get("hasUpdate")],
        error="", checked_at=datetime.now(timezone.utc),
    )
