"""Fork: System → Database — backups, restore, compaction, integrity check,
cleanup."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import maintenance
from ..db import get_session
from ..jobs import maintenance_jobs, tasks
from .queue import set_queue_paused

router = APIRouter(tags=["database"])

# one maintenance operation at a time
_busy = asyncio.Lock()


class BackupOut(BaseModel):
    name: str
    kind: str
    created_at: str
    size: int


class DatabaseInfoOut(BaseModel):
    database_bytes: int
    wal_bytes: int
    tables: dict[str, int]
    backups: list[BackupOut]


class VacuumOut(BaseModel):
    before_bytes: int
    after_bytes: int


class IntegrityOut(BaseModel):
    ok: bool
    result: str


class CleanupIn(BaseModel):
    retention_days: int = 0


def _out(info: maintenance.BackupInfo) -> BackupOut:
    return BackupOut(
        name=info.name, kind=info.kind, created_at=info.created_at.isoformat(), size=info.size,
    )


@router.get("/system/database", response_model=DatabaseInfoOut)
async def database_info():
    sizes = await asyncio.to_thread(maintenance.file_sizes)
    tables = await asyncio.to_thread(maintenance.table_counts)
    backups = await asyncio.to_thread(maintenance.list_backups)
    return DatabaseInfoOut(
        database_bytes=sizes["database"], wal_bytes=sizes["wal"],
        tables=tables, backups=[_out(info) for info in backups],
    )


@router.post("/system/database/backups", response_model=BackupOut, status_code=201)
async def create_backup():
    async with _busy:
        return _out(await asyncio.to_thread(maintenance.create_backup, "manual"))


@router.get("/system/database/backups/{name}")
async def download_backup(name: str):
    try:
        path = maintenance.backup_path(name)
    except FileNotFoundError:
        raise HTTPException(404, "Backup not found") from None
    return FileResponse(path, media_type="application/zip", filename=name)


@router.delete("/system/database/backups/{name}", status_code=204)
async def delete_backup(name: str):
    try:
        await asyncio.to_thread(maintenance.delete_backup, name)
    except FileNotFoundError:
        raise HTTPException(404, "Backup not found") from None


@router.post("/system/database/backups/upload", response_model=BackupOut, status_code=201)
async def upload_backup(file: UploadFile = File(...)):
    """Store an uploaded backup (a Mangarr backup zip or a bare mangarr.db).
    Restoring it is a separate step."""
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "upload"
        with dest.open("wb") as out:
            await asyncio.to_thread(shutil.copyfileobj, file.file, out)
        try:
            info = await asyncio.to_thread(maintenance.store_upload, dest)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    return _out(info)


@router.post("/system/database/backups/{name}/restore", status_code=202)
async def restore_backup(name: str, session: AsyncSession = Depends(get_session)):
    """Stage the backup and restart; it replaces the database on startup
    (after saving a pre-restore copy of the current one)."""
    async with _busy:
        try:
            await asyncio.to_thread(maintenance.stage_restore, name)
        except FileNotFoundError:
            raise HTTPException(404, "Backup not found") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        await set_queue_paused(session, True)
        await maintenance_jobs.wait_for_idle_queue(timeout=120)
        maintenance.request_restart()
    return {"detail": "Restoring — Mangarr restarts now. Reload the page in about 30 seconds."}


@router.post("/system/database/integrity", response_model=IntegrityOut)
async def integrity_check():
    async with _busy:
        result = await asyncio.to_thread(maintenance.integrity_check)
    return IntegrityOut(ok=result.strip() == "ok", result=result)


@router.post("/system/database/vacuum", response_model=VacuumOut)
async def vacuum(session: AsyncSession = Depends(get_session)):
    """Pause the queue, let running downloads finish, compact, then restore
    the previous pause state."""
    async with _busy:
        was_paused = await tasks.queue_paused(session)
        await set_queue_paused(session, True)
        try:
            if not await maintenance_jobs.wait_for_idle_queue(timeout=600):
                raise HTTPException(409, "Downloads are still running; try again shortly")
            await session.close()
            before, after = await asyncio.to_thread(maintenance.vacuum)
        finally:
            if not was_paused:
                await set_queue_paused(session, False)
    return VacuumOut(before_bytes=before, after_bytes=after)


@router.post("/system/database/cleanup")
async def cleanup(body: CleanupIn):
    async with _busy:
        return await maintenance_jobs.cleanup(body.retention_days)
