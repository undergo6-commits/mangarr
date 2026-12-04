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

# one maintenance operation at a time — shared with the scheduled backup
# job (review M-12)
_busy = maintenance_jobs.busy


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
    with tempfile.TemporaryDirectory(dir=maintenance.backup_dir()) as tmp:
        dest = Path(tmp) / "upload"
        try:
            await asyncio.to_thread(_save_upload, file.file, dest)
        except ValueError as exc:
            raise HTTPException(413, str(exc)) from None
        try:
            info = await asyncio.to_thread(maintenance.store_upload, dest)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    return _out(info)


def _save_upload(source, dest: Path) -> None:
    """Review M-05: copy an upload to disk, giving up before it can fill the
    disk the backups live on."""
    room = shutil.disk_usage(dest.parent).free - 256 * 1024 * 1024
    written = 0
    with dest.open("wb") as out:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if written > room:
                raise ValueError("upload is larger than the free disk space allows")
            out.write(chunk)


@router.post("/system/database/backups/{name}/restore", status_code=202)
async def restore_backup(name: str, session: AsyncSession = Depends(get_session)):
    """Stage the backup and restart; it replaces the database on startup
    (after saving a pre-restore copy of the current one).

    Review M-01: check the backup, pause the queue and wait for running
    downloads before anything is staged; if they don't finish, nothing is
    staged, nothing restarts and the previous pause state comes back."""
    async with _busy:
        try:
            path = maintenance.backup_path(name)
            await asyncio.to_thread(maintenance.validate_backup, path)
        except FileNotFoundError:
            raise HTTPException(404, "Backup not found") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        was_paused = await tasks.queue_paused(session)
        await set_queue_paused(session, True)
        staged = False
        try:
            if not await maintenance_jobs.wait_for_idle_queue(timeout=120):
                raise HTTPException(409, "Downloads are still running; nothing was restored. Try again shortly")
            try:
                await asyncio.to_thread(maintenance.stage_restore, name)
            except FileNotFoundError:
                raise HTTPException(404, "Backup not found") from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            staged = True
        finally:
            if not staged and not was_paused:
                await set_queue_paused(session, False)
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
