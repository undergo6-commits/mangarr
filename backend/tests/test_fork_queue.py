"""Fork: parallel direct downloads (one per source) and queue pause."""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.api import queue as queue_api
from mangarr.jobs import tasks
from mangarr.models import Base, Download, DownloadKind, DownloadStatus, Setting


@pytest.fixture
async def maker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "session_scope", maker)
    tasks.ACTIVE_DIRECT.clear()
    yield maker
    tasks.ACTIVE_DIRECT.clear()
    await engine.dispose()


async def _queue(maker, sources, parallel="1", paused=False):
    async with maker() as session:
        session.add(Setting(key="direct_parallel_downloads", value=parallel))
        if paused:
            session.add(Setting(key="queue_paused", value="true"))
        for i, source in enumerate(sources):
            session.add(Download(
                kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                source_name=source, payload=f"c{i}", title=f"chapter {i}",
            ))
        await session.commit()


def _fake_runner(log, running, peak, delay=0.05):
    async def run(session, dl):
        running.append(dl.source_name)
        assert running.count(dl.source_name) == 1, "two downloads from one source at once"
        peak[0] = max(peak[0], len(running))
        log.append(dl.source_name)
        await asyncio.sleep(delay)
        dl.status = DownloadStatus.DONE
        await session.commit()
        running.remove(dl.source_name)
    return run


async def test_sources_download_in_parallel_but_one_at_a_time_each(maker, monkeypatch):
    await _queue(maker, ["a", "a", "b", "c", "b"], parallel="3")
    log, running, peak = [], [], [0]
    monkeypatch.setattr(tasks, "_run_direct_download", _fake_runner(log, running, peak))

    await tasks.process_direct_queue()

    assert sorted(log) == ["a", "a", "b", "b", "c"]
    assert peak[0] == 3
    async with maker() as session:
        statuses = (await session.scalars(select(Download.status))).all()
    assert set(statuses) == {DownloadStatus.DONE}


async def test_parallel_limit_of_one_keeps_the_old_sequential_order(maker, monkeypatch):
    await _queue(maker, ["a", "b", "c"], parallel="1")
    log, running, peak = [], [], [0]
    monkeypatch.setattr(tasks, "_run_direct_download", _fake_runner(log, running, peak))

    await tasks.process_direct_queue()

    assert log == ["a", "b", "c"]
    assert peak[0] == 1


async def test_paused_queue_starts_nothing_until_resumed(maker, monkeypatch):
    await _queue(maker, ["a", "b"], parallel="2", paused=True)
    log, running, peak = [], [], [0]
    monkeypatch.setattr(tasks, "_run_direct_download", _fake_runner(log, running, peak))

    await tasks.process_direct_queue()
    assert log == []

    async with maker() as session:
        state = await queue_api.resume_queue(session)
    assert state.paused is False
    await tasks.process_direct_queue()
    assert sorted(log) == ["a", "b"]


async def test_pause_state_is_not_a_settings_page_key(maker):
    from mangarr import settings_service

    assert "queue_paused" not in settings_service.DEFAULTS
    async with maker() as session:
        await queue_api.pause_queue(session)
        values = await settings_service.get_all(session)
        assert "queue_paused" not in values
        assert await tasks.queue_paused(session)
