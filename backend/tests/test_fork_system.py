"""Fork: System pages — logs buffer, tasks, health, blocklist, statistics."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import health, logbuffer
from mangarr.api import sysinfo
from mangarr.jobs import tasks, tracking
from mangarr.models import (
    Base,
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    RootFolder,
    Series,
)


@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sys.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def test_log_buffer_filters_by_level_and_text():
    handler = logbuffer.MemoryHandler(capacity=10)
    logger = logging.getLogger("mangarr.test_fork_system")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    old = logbuffer.handler
    logbuffer.handler = handler
    try:
        logger.info("chapter imported")
        logger.warning("source asura is failing")
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("direct download 7 failed")
        assert [e.message for e in logbuffer.query("WARNING")] == [
            "direct download 7 failed", "source asura is failing",
        ]
        assert [e.message for e in logbuffer.query("DEBUG", "asura")] == ["source asura is failing"]
        assert "ValueError: boom" in logbuffer.query("ERROR")[0].exception
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        assert logbuffer.count_since(since, "boom") == 1
    finally:
        logbuffer.handler = old
        logger.removeHandler(handler)


async def test_manual_task_runs_once_at_a_time():
    started = asyncio.Event()
    release = asyncio.Event()

    async def job():
        started.set()
        await release.wait()

    tracking.register_manual("fork_test_task", job)
    assert tracking.start_manual("fork_test_task")
    await started.wait()
    assert not tracking.start_manual("fork_test_task")
    assert tracking.runs["fork_test_task"].running
    release.set()
    await asyncio.sleep(0.05)
    assert not tracking.runs["fork_test_task"].running
    assert tracking.runs["fork_test_task"].error == ""


async def test_health_flags_missing_root_and_paused_queue(session, tmp_path, monkeypatch):
    from mangarr.config import config
    from mangarr.models import Setting

    monkeypatch.setattr(config, "data_dir", tmp_path)
    monkeypatch.setattr(health, "_checks_cache", None)

    missing = RootFolder(path=str(tmp_path / "not-mounted"))
    present = RootFolder(path=str(tmp_path))
    session.add_all([missing, present, Setting(key="queue_paused", value="true")])
    await session.commit()

    checks = await health.run_checks(session)

    sources = [(c.level, c.source) for c in checks]
    assert ("error", "Root folder") in sources
    assert ("info", "Queue") in sources
    assert all("not-mounted" in c.message for c in checks if c.source == "Root folder")
    disks = await health.disk_space(session)
    assert {d.available for d in disks if d.path == str(tmp_path)} == {True}


async def test_health_names_skipped_sources(session, tmp_path, monkeypatch):
    import json
    import time

    from mangarr.config import config
    from mangarr.sources import registry, suwayomi

    monkeypatch.setattr(config, "data_dir", tmp_path)
    monkeypatch.setattr(health, "_checks_cache", None)
    monkeypatch.setattr(registry, "DIRECT_SOURCES", dict(registry.DIRECT_SOURCES))
    monkeypatch.setattr(suwayomi, "_signature", None)
    suwayomi.sync(registry.DIRECT_SOURCES, {
        "suwayomi_enabled": "true", "suwayomi_url": "http://suwa:4567",
        "suwayomi_sources": json.dumps([{"id": "7", "name": "Flame Comics", "lang": "en"}]),
    })
    tasks._source_retry_at["suwa-7"] = time.monotonic() + 600
    tasks._source_retry_at["suwa-999"] = time.monotonic() + 600  # no longer selected

    messages = [c.message for c in await health.run_checks(session) if c.source == "Source"]

    assert any(m.startswith("Flame Comics (EN) · Suwayomi is failing") for m in messages)
    assert any(m.startswith("suwa-999 is failing") for m in messages)
    assert not any(m.startswith("suwa-7 ") for m in messages)


async def test_blocklist_lists_and_clears_blocking_failures(session):
    series = Series(title="Blocked", sort_title="blocked")
    chapter = Chapter(number=4.0, monitored=True)
    series.chapters.append(chapter)
    session.add(series)
    await session.flush()
    blocking = Download(series_id=series.id, chapter_id=chapter.id, kind=DownloadKind.DIRECT,
                        status=DownloadStatus.FAILED, source_name="asura", payload="c4",
                        error="asura returned no pages for chapter 4")
    expired = Download(series_id=series.id, chapter_id=chapter.id, kind=DownloadKind.DIRECT,
                       status=DownloadStatus.FAILED, source_name="other", payload="c4",
                       error="old", updated_at=datetime.now(timezone.utc) - timedelta(days=10))
    session.add_all([blocking, expired])
    await session.commit()

    out = await sysinfo.get_blocklist(session)
    assert [(i.id, i.series_title, i.chapter_number) for i in out.items] == [(blocking.id, "Blocked", 4.0)]
    assert out.items[0].expires_at - out.items[0].failed_at == tasks.FAILED_GRAB_RETRY_AFTER

    cleared = await sysinfo.clear_blocklist(sysinfo.ClearIn(ids=[blocking.id]), session)
    assert cleared == {"cleared": 1}
    assert (await sysinfo.get_blocklist(session)).items == []


async def test_stats_counts(session, tmp_path):
    root = RootFolder(path=str(tmp_path))
    series = Series(title="S", sort_title="s", root_folder=root)
    series.chapters.extend([
        Chapter(number=1.0, monitored=True, downloaded=True, file_source="asura"),
        Chapter(number=2.0, monitored=True, downloaded=False),
        Chapter(number=3.0, monitored=False, downloaded=False),
    ])
    session.add(series)
    await session.flush()
    session.add(HistoryEvent(series_id=series.id, event="imported", source_name="asura"))
    await session.commit()

    stats = await sysinfo.get_stats(session)

    assert (stats.series_total, stats.chapters_total, stats.chapters_downloaded) == (1, 3, 1)
    assert stats.chapters_missing_monitored == 1
    assert stats.imported_7d == 1
    assert [(r.series, r.chapters_downloaded) for r in stats.roots] == [(1, 1)]
    assert [(s.source_name, s.chapters_on_disk, s.imported_30d) for s in stats.sources] == [("asura", 1, 1)]


def test_library_size_walks_folders(tmp_path):
    (tmp_path / "A").mkdir()
    (tmp_path / "A" / "c1.cbz").write_bytes(b"x" * 10)
    (tmp_path / "A" / "c2.cbz").write_bytes(b"x" * 5)
    assert health.library_size([str(tmp_path)]) == {str(tmp_path): (15, 2)}


async def test_health_results_are_shared_for_a_short_while(session, tmp_path, monkeypatch):
    from mangarr.config import config

    monkeypatch.setattr(config, "data_dir", tmp_path)
    monkeypatch.setattr(health, "_checks_cache", None)
    runs = []
    real = health._run_checks

    async def counted(db):
        runs.append(1)
        return await real(db)

    monkeypatch.setattr(health, "_run_checks", counted)
    await health.run_checks(session)
    await health.run_checks(session)
    assert len(runs) == 1
    await health.run_checks(session, fresh=True)
    assert len(runs) == 2


async def test_file_work_gets_its_own_larger_pool():
    import asyncio
    import threading

    from mangarr import workers

    workers.install_default_pool()
    names = await asyncio.gather(*(asyncio.to_thread(lambda: threading.current_thread().name) for _ in range(3)))
    assert all(name.startswith("mangarr-file") for name in names)
    probe = await workers.run_in(workers.PROBES, lambda: threading.current_thread().name)
    assert probe.startswith("mangarr-probe")


async def test_source_health_ignores_suwayomi_server_failures(session, tmp_path, monkeypatch):
    from mangarr.config import config

    monkeypatch.setattr(config, "data_dir", tmp_path)
    monkeypatch.setattr(health, "_checks_cache", None)
    for i in range(15):
        session.add(Download(
            kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED, source_name="suwa-1",
            error="Suwayomi: org.h2.jdbc.JdbcSQLNonTransientConnectionException: "
                  "The database has been closed",
        ))
        session.add(Download(
            kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED, source_name="site",
            error="chapter images are broken",
        ))
    await session.commit()

    checks = [c.message for c in await health.run_checks(session) if c.source == "Source"]

    assert any(m.startswith("site: 15 failed") for m in checks)
    assert not any("suwa-1" in m for m in checks)
