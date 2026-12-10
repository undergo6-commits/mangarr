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


async def test_cooling_sources_and_suwayomi_cap_are_respected(maker, monkeypatch):
    await _queue(maker, ["a", "suwa-1", "suwa-2", "suwa-3", "b"], parallel="5")
    tasks._source_retry_at["b"] = __import__("time").monotonic() + 600  # b is sitting out
    log, running, peak = [], [], [0]
    seen_suwa = []
    runner = _fake_runner(log, running, peak, delay=0.05)

    async def tracked(session, dl):
        seen_suwa.append(sum(1 for n in running if n.startswith("suwa-")))
        await runner(session, dl)

    monkeypatch.setattr(tasks, "_run_direct_download", tracked)
    await tasks.process_direct_queue()
    assert sorted(log) == ["a", "suwa-1", "suwa-2", "suwa-3"]   # b skipped while cooling
    assert max(seen_suwa) < tasks.SUWAYOMI_PARALLEL


async def test_queue_summary_and_remove_matching(maker):
    await _queue(maker, ["a", "a", "b"])
    async with maker() as session:
        rows = (await session.scalars(select(Download))).all()
        rows[0].status = DownloadStatus.FAILED
        rows[0].error = "boom"
        await session.commit()
        summary = await queue_api.queue_summary(session)
        assert (summary.total, summary.queued, summary.failed) == (3, 2, 1)
        assert summary.by_source["a"] == {"queued": 1, "downloading": 0, "failed": 1}
        removed = await queue_api.remove_matching(queue_api.RemoveMatchingIn(status="queued", source_name="a"), session)
        assert removed.removed == 1
        listed = await queue_api.get_queue(session, limit=10, series_id=None)
        assert [item.source_name for item in listed] == ["b", "a"]   # queued first, then failures


async def test_bulk_retry_requeues_failed_items_and_skips_the_rest(maker):
    async with maker() as session:
        rows = [
            Download(kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="c0", title="failed", error="page 3 failed"),
            Download(kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                     source_name="a", payload="c1", title="duplicate",
                     error="duplicate pages rejected: chapter 2 has the same ordered page images"),
            Download(kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                     source_name="a", payload="c2", title="queued"),
        ]
        session.add_all(rows)
        await session.commit()
        ids = [row.id for row in rows]

        out = await queue_api.retry_failed_downloads(
            queue_api.AlternativeIn(ids=[*ids, 999_999]), session
        )

        assert out.retried == 1
        skipped = {item.id: item.reason for item in out.skipped}
        assert set(skipped) == {ids[1], ids[2], 999_999}
        assert "Try another source" in skipped[ids[1]]
        statuses = {
            row.id: row.status
            for row in (await session.scalars(select(Download))).all()
        }
        assert statuses[ids[0]] == DownloadStatus.QUEUED
        assert statuses[ids[1]] == DownloadStatus.FAILED


async def test_bulk_retry_includes_duplicates_when_the_duplicate_check_is_off(maker):
    """With "Reject duplicate chapters" off, the same pages are kept, so a
    chapter rejected earlier as a duplicate is worth retrying from its source."""
    async with maker() as session:
        session.add(Setting(key="reject_duplicate_chapters", value="false"))
        row = Download(kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                       source_name="a", payload="c1", title="duplicate",
                       error="duplicate pages rejected: chapter 2 has the same ordered page images")
        session.add(row)
        await session.commit()

        out = await queue_api.retry_failed_downloads(queue_api.AlternativeIn(ids=[row.id]), session)

        assert out.retried == 1
        assert out.skipped == []
        await session.refresh(row)
        assert row.status == DownloadStatus.QUEUED
        assert row.error == ""


async def test_bulk_retry_skips_a_source_blocked_for_the_series(maker):
    """Review M-32: bulk Retry doesn't bypass a per-series block."""
    from mangarr.models import Series

    async with maker() as session:
        series = Series(title="S", sort_title="s", blocked_sources="a")
        session.add(series)
        await session.commit()
        row = Download(kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED, series_id=series.id,
                       source_name="a", payload="c0", title="x", error="no pages")
        session.add(row)
        await session.commit()

        out = await queue_api.retry_failed_downloads(queue_api.AlternativeIn(ids=[row.id]), session)

        assert out.retried == 0
        assert "blocked for this series" in out.skipped[0].reason
