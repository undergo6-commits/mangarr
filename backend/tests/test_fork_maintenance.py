"""Fork: database backups, restore staging, compaction and cleanup."""

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import maintenance
from mangarr.config import config
from mangarr.jobs import maintenance_jobs
from mangarr.models import Base, Download, DownloadKind, DownloadStatus, HistoryEvent, Series


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "data_dir", tmp_path)
    conn = sqlite3.connect(tmp_path / "mangarr.db")
    for table in ("series", "chapters", "root_folders"):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, x TEXT)")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO series (x) VALUES ('original')")
    conn.commit()
    conn.close()
    (tmp_path / "api_key").write_text("secret-key")
    return tmp_path


def _series_names(path):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT x FROM series ORDER BY id")]
    finally:
        conn.close()


def test_backup_restore_round_trip(data_dir):
    backup = maintenance.create_backup("manual")
    conn = sqlite3.connect(data_dir / "mangarr.db")
    conn.execute("INSERT INTO series (x) VALUES ('added later')")
    conn.commit()
    conn.close()

    maintenance.stage_restore(backup.name)
    assert maintenance.apply_pending_restore()

    assert _series_names(data_dir / "mangarr.db") == ["original"]
    assert (data_dir / "api_key").read_text() == "secret-key"
    kinds = sorted(info.kind for info in maintenance.list_backups())
    assert kinds == ["manual", "pre-restore"]
    conn = sqlite3.connect(data_dir / "mangarr.db")
    assert conn.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone() == ("true",)
    conn.close()
    assert not maintenance.apply_pending_restore()


def test_scheduled_pruning_keeps_newest_and_never_manual(data_dir):
    manual = maintenance.create_backup("manual")
    for _ in range(3):
        maintenance.create_backup("scheduled")
        time.sleep(0.02)
    newest = maintenance.latest_scheduled()

    assert maintenance.prune_scheduled(1) == 2

    names = [info.name for info in maintenance.list_backups()]
    assert names.count(manual.name) == 1
    assert [i.name for i in maintenance.list_backups() if i.kind == "scheduled"] == [newest.name]


def test_invalid_uploads_and_names_are_rejected(data_dir):
    junk = data_dir / "junk.db"
    junk.write_text("not a database")
    with pytest.raises(ValueError):
        maintenance.store_upload(junk)
    with pytest.raises(FileNotFoundError):
        maintenance.backup_path("../mangarr.db")


def test_vacuum_and_integrity(data_dir):
    before, after = maintenance.vacuum()
    assert before > 0 and after > 0
    assert maintenance.integrity_check() == "ok"


async def test_cleanup_respects_retention(tmp_path, monkeypatch):
    # review M-04: old failures are removed with the rest of the history
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(maintenance_jobs, "session_scope", maker)
    old = datetime.now(timezone.utc) - timedelta(days=100)
    async with maker() as session:
        series = Series(title="Kept", sort_title="kept")
        session.add(series)
        await session.flush()
        session.add_all([
            HistoryEvent(series_id=series.id, event="grabbed", source_name="a", detail="", created_at=old),
            HistoryEvent(series_id=series.id, event="grabbed", source_name="a", detail=""),
            Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.DONE,
                     source_name="a", payload="x", title="old done", updated_at=old),
            Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="y", title="old failure", updated_at=old),
            HistoryEvent(series_id=999, event="grabbed", source_name="a", detail=""),
        ])
        await session.commit()

    kept = await maintenance_jobs.cleanup(0)
    assert kept["orphaned_history"] == 1 and "history" not in kept

    removed = await maintenance_jobs.cleanup(90)
    assert removed["history"] == 1
    assert removed["finished_downloads"] == 1
    assert removed["old_failures"] == 1
    async with maker() as session:
        titles = (await session.scalars(select(Download.title))).all()
    assert titles == []
    await engine.dispose()
