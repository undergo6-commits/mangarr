"""Fork: Kavita scan queue — System → Status list, retry, and a per-series
"Rescan in Kavita" button (Kavita review KR-12, KR-13)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import kavita, kavita_sync, settings_service
from ..db import get_session
from ..models import KavitaSync, Series

router = APIRouter(tags=["kavita"])


class KavitaScanOut(BaseModel):
    series_id: int
    title: str
    pending: bool
    reason: str
    attempts: int
    due_at: datetime | None
    last_error: str
    last_scan_at: datetime | None
    last_scan_kind: str


class KavitaQueueOut(BaseModel):
    configured: bool
    items: list[KavitaScanOut]


@router.get("/system/kavita", response_model=KavitaQueueOut)
async def kavita_queue(session: AsyncSession = Depends(get_session)):
    values = await settings_service.get_all(session)
    return KavitaQueueOut(
        configured=kavita.is_configured(values),
        items=[KavitaScanOut(**item) for item in await kavita_sync.status(session)],
    )


async def _rescan(session: AsyncSession, series_id: int, reason: str) -> None:
    values = await settings_service.get_all(session)
    if not kavita.is_configured(values):
        raise HTTPException(409, "The Kavita connection is not enabled")
    if await session.get(Series, series_id) is None:
        raise HTTPException(404, "Series not found")
    await session.close()
    await kavita_sync.request_scan(series_id, reason, immediate=True)


@router.post("/system/kavita/{series_id}/retry", status_code=202)
async def retry_kavita_scan(series_id: int, session: AsyncSession = Depends(get_session)):
    if await session.get(KavitaSync, series_id) is None:
        raise HTTPException(404, "Nothing queued for this series")
    await _rescan(session, series_id, "retry")
    return {"detail": "Queued"}


@router.post("/series/{series_id}/kavita-rescan", status_code=202)
async def rescan_series_in_kavita(series_id: int, session: AsyncSession = Depends(get_session)):
    await _rescan(session, series_id, "manual")
    return {"detail": "Kavita scan queued"}
