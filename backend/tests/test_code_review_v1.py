"""Fixes from Mangarr Code Review V1.0 (M-01 ... M-19)."""

import asyncio
import logging
import sqlite3
import threading
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import health, logbuffer, maintenance
from mangarr.api import database as database_api
from mangarr.api import queue as queue_api
from mangarr.config import config
from mangarr.jobs import chapter_cleanup, maintenance_jobs, tasks
from mangarr.models import (
    Base,
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    RootFolder,
    Series,
    SeriesSourceLink,
    Setting,
)


@pytest.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'review.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "data_dir", data)
    conn = sqlite3.connect(data / "mangarr.db")
    for table in ("series", "chapters", "root_folders"):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, x TEXT)")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO series (x) VALUES ('original')")
    conn.commit()
    conn.close()
    (data / "api_key").write_text("secret-key")
    return data


def _series_names(path):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT x FROM series ORDER BY id")]
    finally:
        conn.close()


def _add_series_row(path, name):
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO series (x) VALUES (?)", (name,))
    conn.commit()
    conn.close()


# ---- M-01: restore waits for downloads before staging anything -----------

async def test_restore_stages_nothing_when_downloads_dont_finish(data_dir, maker, monkeypatch):
    backup = maintenance.create_backup("manual")
    restarts = []
    monkeypatch.setattr(maintenance, "request_restart", lambda *a: restarts.append(1))

    async def never_idle(timeout):
        return False

    monkeypatch.setattr(maintenance_jobs, "wait_for_idle_queue", never_idle)
    async with maker() as session:
        with pytest.raises(HTTPException) as err:
            await database_api.restore_backup(backup.name, session=session)
        assert err.value.status_code == 409
        assert await tasks.queue_paused(session) is False
    assert not (data_dir / maintenance.PENDING_RESTORE).exists()
    assert restarts == []


async def test_restore_keeps_a_queue_that_was_already_paused(data_dir, maker, monkeypatch):
    backup = maintenance.create_backup("manual")
    monkeypatch.setattr(maintenance, "request_restart", lambda *a: None)

    async def never_idle(timeout):
        return False

    monkeypatch.setattr(maintenance_jobs, "wait_for_idle_queue", never_idle)
    async with maker() as session:
        session.add(Setting(key="queue_paused", value="true"))
        await session.commit()
        with pytest.raises(HTTPException):
            await database_api.restore_backup(backup.name, session=session)
        assert await tasks.queue_paused(session) is True


async def test_restore_stages_once_idle(data_dir, maker, monkeypatch):
    backup = maintenance.create_backup("manual")
    restarts = []
    monkeypatch.setattr(maintenance, "request_restart", lambda *a: restarts.append(1))

    async def idle(timeout):
        return True

    monkeypatch.setattr(maintenance_jobs, "wait_for_idle_queue", idle)
    async with maker() as session:
        await database_api.restore_backup(backup.name, session=session)
    assert (data_dir / maintenance.PENDING_RESTORE).exists()
    assert restarts == [1]


# ---- M-02: a failed unpack leaves the current database usable ------------

def test_failed_unpack_keeps_the_current_database(data_dir, monkeypatch):
    backup = maintenance.create_backup("manual")
    _add_series_row(data_dir / "mangarr.db", "added later")
    maintenance.stage_restore(backup.name)

    real_extract = zipfile.ZipFile.extract

    def failing_extract(self, member, path=None, pwd=None):
        if path is not None and ".restore-work" in str(path):
            raise OSError("disk full")
        return real_extract(self, member, path, pwd)

    monkeypatch.setattr(zipfile.ZipFile, "extract", failing_extract)
    assert not maintenance.apply_pending_restore()
    assert _series_names(data_dir / "mangarr.db") == ["original", "added later"]
    assert not (data_dir / ".restore-work").exists()


def test_restore_replaces_database_and_drops_old_wal(data_dir):
    backup = maintenance.create_backup("manual")
    conn = sqlite3.connect(data_dir / "mangarr.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("INSERT INTO series (x) VALUES ('in the wal')")
    conn.commit()
    conn.close()
    maintenance.stage_restore(backup.name)
    assert maintenance.apply_pending_restore()
    assert _series_names(data_dir / "mangarr.db") == ["original"]
    assert not (data_dir / maintenance.PENDING_RESTORE).exists()


# ---- M-05: backups are bounded and only known files are restored ---------

def _zip_with(path, entries):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries:
            archive.writestr(name, data)


def test_restore_skips_files_that_are_not_ours(data_dir):
    db = (data_dir / "mangarr.db").read_bytes()
    name = "mangarr_backup_20260101_000000_uploaded.zip"
    _zip_with(maintenance.backup_dir() / name, [
        ("mangarr.db", db), ("api_key", "restored-key"), ("evil.sh", "rm -rf /"),
    ])
    maintenance.stage_restore(name)
    assert maintenance.apply_pending_restore()
    assert (data_dir / "api_key").read_text() == "restored-key"
    assert not (data_dir / "evil.sh").exists()


def test_backups_with_duplicate_or_too_many_entries_are_rejected(data_dir, recwarn):
    db = (data_dir / "mangarr.db").read_bytes()
    dupes = data_dir / "dupes.zip"
    _zip_with(dupes, [("mangarr.db", db), ("mangarr.db", db)])
    with pytest.raises(ValueError, match="duplicate"):
        maintenance.validate_backup(dupes)

    many = data_dir / "many.zip"
    _zip_with(many, [("mangarr.db", db)] + [(f"f{i}", "x") for i in range(maintenance.MAX_BACKUP_ENTRIES)])
    with pytest.raises(ValueError, match="entries"):
        maintenance.validate_backup(many)


def test_upload_larger_than_free_space_is_refused(tmp_path, monkeypatch):
    import io
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(database_api.shutil, "disk_usage", lambda p: usage(0, 0, 256 * 1024 * 1024 + 10))
    with pytest.raises(ValueError):
        database_api._save_upload(io.BytesIO(b"x" * 100), tmp_path / "upload")


# ---- M-03: bulk metadata fixes commit before the next archive ------------
# (covered by the bulk-resolve tests in test_metadata_issues.py; the change is
# a commit between chapter groups)


# ---- M-04: old failures are cleaned up with the rest of the history ------

async def test_cleanup_removes_old_failures_but_keeps_cooldowns(maker, monkeypatch):
    monkeypatch.setattr(maintenance_jobs, "session_scope", maker)
    old = datetime.now(timezone.utc) - timedelta(days=100)
    recent = datetime.now(timezone.utc) - timedelta(days=2)
    async with maker() as session:
        series = Series(title="Kept", sort_title="kept")
        session.add(series)
        await session.flush()
        session.add_all([
            Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="1", title="old failure", updated_at=old),
            Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="2", title="recent failure", updated_at=recent),
            Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="3", title="old removed", updated_at=old,
                     error=tasks.REMOVED_BY_USER),
        ])
        await session.commit()

    assert "old_failures" not in await maintenance_jobs.cleanup(0)
    removed = await maintenance_jobs.cleanup(30)
    assert removed["old_failures"] == 2
    async with maker() as session:
        assert (await session.scalars(select(Download.title))).all() == ["recent failure"]


# ---- M-06: a hung mount does not pile up probes --------------------------

async def test_stalled_probe_is_not_started_twice_and_cools_down(monkeypatch):
    monkeypatch.setattr(health, "PATH_TIMEOUT", 0.05)
    monkeypatch.setattr(health, "_outstanding", {})
    monkeypatch.setattr(health, "_stalled_until", {})
    release = threading.Event()
    calls = []

    def hung(path):
        calls.append(path)
        release.wait(5)
        return "done"

    try:
        with pytest.raises(asyncio.TimeoutError):
            await health._with_timeout(hung, "/mnt/hung")
        # cooling down: answered at once, no new thread
        with pytest.raises(asyncio.TimeoutError):
            await health._with_timeout(hung, "/mnt/hung")
        assert calls == ["/mnt/hung"]
        # after the cooldown the same probe is still running: it is reused
        health._stalled_until.clear()
        with pytest.raises(asyncio.TimeoutError):
            await health._with_timeout(hung, "/mnt/hung")
        assert calls == ["/mnt/hung"]
    finally:
        release.set()
    await asyncio.sleep(0.1)
    # the mount answered: the next probe is a fresh one and succeeds
    assert "/mnt/hung" not in str(health._outstanding)
    health._stalled_until.clear()
    assert await health._with_timeout(lambda p: "ok", "/mnt/hung") == "ok"


# ---- M-07: bulk removal only touches rows still in the selected status ---

async def test_remove_matching_skips_rows_that_started_meanwhile(maker):
    async with maker() as session:
        dl = Download(kind=DownloadKind.DIRECT, status=DownloadStatus.DOWNLOADING,
                      source_name="a", payload="x", title="started")
        session.add(dl)
        await session.commit()
        assert await queue_api._remove_downloads(session, [dl.id], [DownloadStatus.QUEUED]) == 0
        await session.refresh(dl)
        assert dl.status == DownloadStatus.DOWNLOADING


# ---- M-09: the queue list always has a limit ----------------------------

async def test_queue_list_is_bounded_by_default(maker):
    async with maker() as session:
        session.add_all(
            Download(kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                     source_name="a", payload=str(i), title=str(i))
            for i in range(queue_api.QUEUE_LIMIT_DEFAULT + 5)
        )
        await session.commit()
        assert len(await queue_api.get_queue(session)) == queue_api.QUEUE_LIMIT_DEFAULT


# ---- M-12: scheduled maintenance shares the manual operations' lock ------

def test_database_api_and_scheduler_share_one_lock():
    assert database_api._busy is maintenance_jobs.busy


async def test_scheduled_maintenance_waits_for_a_manual_operation(maker, monkeypatch):
    ran = []

    async def fake(values):
        ran.append(1)

    async def no_settings(session):
        return {}

    monkeypatch.setattr(maintenance_jobs, "session_scope", maker)
    monkeypatch.setattr(maintenance_jobs.settings_service, "get_all", no_settings)
    monkeypatch.setattr(maintenance_jobs, "_scheduled_maintenance", fake)
    async with maintenance_jobs.busy:
        job = asyncio.create_task(maintenance_jobs.run_scheduled_maintenance())
        await asyncio.sleep(0.05)
        assert ran == []
    await job
    assert ran == [1]


# ---- M-15 / M-16 / M-17 / M-18: chapter cleanup file deletion ------------

@pytest.fixture
async def cleanup_env(maker, tmp_path, monkeypatch):
    root = tmp_path / "lib"
    folder = root / "S"
    folder.mkdir(parents=True)
    volume = folder / "S - Vol. 01.cbz"
    volume.write_bytes(b"volume")
    own = folder / "S - Ch. 0005.1.cbz"
    own.write_bytes(b"own")
    async with maker() as session:
        series = Series(title="S", sort_title="s", folder_name="S", root_folder=RootFolder(path=str(root)))
        whole = Chapter(number=4, downloaded=True, file_path=str(volume))
        shared_extra = Chapter(number=4.1, downloaded=True, file_path=str(volume))
        own_extra = Chapter(number=5.1, downloaded=True, file_path=str(own))
        series.chapters.extend([whole, shared_extra, own_extra])
        series.source_links.append(SeriesSourceLink(source_name="split", external_id="1"))
        session.add(series)
        await session.commit()
        ids = {"series": series.id, "whole": whole.id, "shared": shared_extra.id, "own": own_extra.id}

    async def settings(session):
        return {"chapter_list_mode": "main"}

    monkeypatch.setattr(chapter_cleanup, "session_scope", maker)
    monkeypatch.setattr(chapter_cleanup.registry, "apply_settings", settings)
    with_files = [
        {"id": ids["shared"], "number": 4.1, "path": str(volume)},
        {"id": ids["own"], "number": 5.1, "path": str(own)},
    ]
    finding = chapter_cleanup.Finding(ids["series"], "S", "full", with_files=list(with_files))
    monkeypatch.setitem(chapter_cleanup.state, "findings", [finding])

    async def still_extra(series, values):
        return chapter_cleanup.Finding(series.id, "S", "full", with_files=list(with_files))

    monkeypatch.setattr(chapter_cleanup, "_judge", still_extra)
    return {"ids": ids, "volume": volume, "own": own, "finding": finding, "maker": maker}


async def test_shared_volume_archive_is_never_deleted(cleanup_env):
    env = cleanup_env
    assert await chapter_cleanup.delete_files(env["ids"]["series"]) == 1
    assert env["volume"].exists()
    assert not env["own"].exists()
    async with env["maker"]() as session:
        numbers = sorted((await session.scalars(select(Chapter.number))).all())
    assert numbers == [4, 4.1]
    finding = env["finding"]
    assert finding.with_files == []
    assert [k["number"] for k in finding.kept] == [4.1]
    assert "shared" in finding.kept[0]["reason"]
    assert chapter_cleanup.state["findings"] == [finding]


async def test_stale_scan_deletes_nothing(cleanup_env, monkeypatch):
    env = cleanup_env

    async def no_longer_extra(series, values):
        return None

    monkeypatch.setattr(chapter_cleanup, "_judge", no_longer_extra)
    assert await chapter_cleanup.delete_files(env["ids"]["series"]) == 0
    assert env["volume"].exists() and env["own"].exists()
    assert len(env["finding"].kept) == 2


async def test_failed_delete_stays_listed_for_a_retry(cleanup_env, monkeypatch):
    env = cleanup_env
    monkeypatch.setattr(chapter_cleanup, "_delete_file", lambda path, root: "could not delete: busy")
    assert await chapter_cleanup.delete_files(env["ids"]["series"]) == 0
    assert [c["number"] for c in env["finding"].with_files] == [5.1]
    async with env["maker"]() as session:
        assert len((await session.scalars(select(Chapter.id))).all()) == 3


# ---- M-19: reading the log buffer while threads log ----------------------

def test_log_queries_survive_concurrent_logging():
    logger = logging.getLogger("mangarr.review-test")
    logger.addHandler(logbuffer.handler)
    logger.setLevel(logging.INFO)
    stop = threading.Event()

    def spam():
        while not stop.is_set():
            logger.info("tick")

    threads = [threading.Thread(target=spam) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for _ in range(300):
            logbuffer.query(text="tick")
            logbuffer.count_since(datetime.now(timezone.utc) - timedelta(minutes=1), "tick")
    finally:
        stop.set()
        for thread in threads:
            thread.join()
        logger.removeHandler(logbuffer.handler)



# ---- end-of-day corrections (review V1.3) ----------------------------------

async def test_a_file_used_by_a_chapter_left_out_of_the_plan_is_kept(cleanup_env, monkeypatch):
    """M-17: chapter 4 is listed for cleanup with an outdated path, so it is
    left out; it still uses the volume file, which must therefore survive
    even though chapter 4.1 (the other user) is in the plan."""
    env = cleanup_env
    finding = env["finding"]
    finding.with_files.append({"id": env["ids"]["whole"], "number": 4, "path": "/elsewhere/stale.cbz"})

    async def still_extra(series, values):
        return chapter_cleanup.Finding(series.id, "S", "full", with_files=list(finding.with_files))

    monkeypatch.setattr(chapter_cleanup, "_judge", still_extra)
    await chapter_cleanup.delete_files(env["ids"]["series"])
    assert env["volume"].exists()
    assert not env["own"].exists()


def test_restored_database_is_paused_before_it_is_swapped_in(data_dir, monkeypatch):
    """M-02: the pause is written into the staged copy, so even a crash right
    after the swap can't start an unpaused restore."""
    backup = maintenance.create_backup("manual")
    maintenance.stage_restore(backup.name)
    seen = []
    real_replace = maintenance.os.replace

    def watching_replace(src, dst):
        if str(dst) == str(data_dir / "mangarr.db"):
            conn = sqlite3.connect(src)
            try:
                seen.append(conn.execute(
                    "SELECT value FROM settings WHERE key = 'queue_paused'").fetchone())
            finally:
                conn.close()
        return real_replace(src, dst)

    monkeypatch.setattr(maintenance.os, "replace", watching_replace)
    assert maintenance.apply_pending_restore()
    assert seen == [("true",)]


async def test_series_cleanup_tells_kavita_when_files_were_deleted(data_dir, maker, monkeypatch):
    """KAV-R05: the series page's Clean up deletes files, so Kavita is told."""
    from types import SimpleNamespace

    from mangarr.api import library as library_api
    from mangarr.library import cleanup as cleanup_module
    from mangarr import kavita_sync
    from mangarr.schemas import CleanupApplyIn

    notified = []
    monkeypatch.setattr(kavita_sync, "notify", lambda values, sid, reason="": notified.append((sid, reason)))
    monkeypatch.setattr(cleanup_module, "apply_cleanup", lambda *a, **k: SimpleNamespace(
        deleted=2, repointed=0, skipped=0, freed_bytes=10))

    async def no_reconcile(session, series):
        return None

    monkeypatch.setattr(library_api, "_reconcile_issues", no_reconcile)
    async with maker() as session:
        series = Series(title="S", sort_title="s", folder_name="S", root_folder=RootFolder(path=str(data_dir)))
        session.add(series)
        await session.commit()
        await library_api.cleanup_apply(series.id, CleanupApplyIn(delete=[]), session)
    assert notified == [(series.id, "cleanup")]
