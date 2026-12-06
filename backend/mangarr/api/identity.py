"""Explicit, bounded, read-only identity preview. No scheduled work."""
import asyncio
from dataclasses import asdict

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import USER_AGENT, kavita, settings_service
from ..db import get_session
from ..models import Series, KavitaSync
from ..identity_reconciliation import MangaBakaClient, MangaBakaError, preview_cached_identity, compare_identity

router = APIRouter(prefix="/identity", tags=["identity"])
_preview_lock = asyncio.Lock()


class PreviewIn(BaseModel):
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=10)


@router.post("/preview")
async def preview(body: PreviewIn, session: AsyncSession = Depends(get_session)):
    if _preview_lock.locked():
        raise HTTPException(409, "An identity preview is already running")
    async with _preview_lock:
        settings = await settings_service.get_all(session)
        if not kavita.is_configured(settings):
            raise HTTPException(409, "Kavita is not configured")
        rows = (await session.execute(
            select(Series.id, Series.title, Series.mangaupdates_id,
                   KavitaSync.kavita_series_id)
            .outerjoin(KavitaSync, KavitaSync.series_id == Series.id)
            .where(Series.id > body.after_id)
            .order_by(Series.id).limit(body.limit + 1)
        )).all()
        await session.close()
        reader = kavita.KavitaClient(settings["kavita_url"], settings["kavita_api_key"])
        items = []
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as http:
                catalog = MangaBakaClient(http)
                for sid, title, muid, kid in rows[:body.limit]:
                    item = {"series_id": sid, "title": title, "cached_kavita_series_id": kid,
                            "mangaupdates_id": muid}
                    try:
                        async with asyncio.timeout(40):
                            result = await preview_cached_identity(reader, catalog, kid, muid)
                            item.update(asdict(result))
                            if result.kavita_id and result.catalog_ids:
                                details = {}
                                for candidate in dict.fromkeys((result.kavita_id, *result.catalog_ids)):
                                    if len(details) >= 5:
                                        raise MangaBakaError("Too many candidates")
                                    record = await catalog.resolve(candidate)
                                    details[candidate] = {k: record.get(k) for k in
                                        ("id", "title", "native_title", "authors", "year", "type")}
                                item["details"] = details
                                item.update(asdict(compare_identity(
                                    details[result.kavita_id]["id"],
                                    [details[c]["id"] for c in result.catalog_ids])))

                    except (MangaBakaError, kavita.KavitaError, ValueError, TimeoutError):
                        item.update(state="unavailable", reason="Identity lookup unavailable",
                                    kavita_id=None, catalog_ids=[])
                    items.append(item)
        finally:
            await reader.close()
        return {"items": items, "next_after_id": items[-1]["series_id"] if len(rows) > body.limit else None,
                "read_only": True}
