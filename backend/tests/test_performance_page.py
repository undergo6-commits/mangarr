"""PERF-08: System → Performance shows numbers Mangarr already collects."""

from __future__ import annotations

import httpx

from mangarr import request_stats
from mangarr.jobs import tracking
from tests.test_catalog_bridge import maker  # noqa: F401 (fixture)


def test_task_run_times_keep_the_last_twenty():
    run = tracking.TaskRun()
    for seconds in range(25):
        run._started = 1.0
        run.finished()
        run.history[-1] = float(seconds)  # deterministic instead of the clock
    assert len(run.history) == tracking.HISTORY == 20
    assert not run.running and run.finished_at is not None


async def test_the_performance_endpoint(maker, monkeypatch, tmp_path):  # noqa: F811
    from mangarr import catalog_bridge, settings_service
    from mangarr.api import performance
    from mangarr.config import config
    from mangarr.jobs import tasks

    monkeypatch.setattr(config, "data_dir", tmp_path)
    (tmp_path / "mangarr.db").write_bytes(b"x" * 100)
    (tmp_path / "mangarr.db-wal").write_bytes(b"x" * 20)
    run = tracking.TaskRun(history=[2.0, 4.0])
    monkeypatch.setitem(tracking.runs, "monitor", run)
    monkeypatch.setattr(tasks, "LAST_PASS", {"series": 3, "seconds": 9.5})
    monkeypatch.setattr(catalog_bridge, "_last_pass", {"calculated": 1})

    request_stats.install()
    request_stats.reset()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        await client.get("http://10.0.0.5:4567/api")
        await client.get("https://site.example/a")

    monkeypatch.setattr(settings_service, "get_all",
                        _fake_settings({"suwayomi_url": "http://10.0.0.5:4567"}))
    async with maker() as session:
        data = await performance.performance(session)

    assert data["monitor"] == {"series": 3, "seconds": 9.5}
    assert data["catalog"] is None  # no check finished yet
    monitor = next(t for t in data["tasks"] if t["id"] == "monitor")
    assert monitor["runs"] == 2 and monitor["average"] == 3.0 and monitor["longest"] == 4.0
    sites = {s["site"]: s for s in data["requests"]["this_hour"]["sites"]}
    assert sites["10.0.0.5"]["name"] == "Suwayomi" and sites["site.example"]["name"] == ""
    files = {f["name"]: f["bytes"] for f in data["storage"]["files"]}
    assert files["mangarr.db"] == 120 and files["metadata-cache.db"] == 0
    assert data["storage"]["free_bytes"] > 0
    request_stats.reset()


def _fake_settings(values):
    async def get_all(session):
        return values

    return get_all


async def test_chapter_activity_and_source_problems(maker, monkeypatch):  # noqa: F811
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone

    from mangarr import source_health
    from mangarr.api import performance
    from mangarr.jobs import tasks
    from mangarr.models import Chapter, HistoryEvent, Series, SourceHealth

    @asynccontextmanager
    async def scope():
        async with maker() as session:
            yield session

    monkeypatch.setattr(source_health, "session_scope", scope)
    monkeypatch.setattr(source_health, "_pauses", [])  # none left over from other tests
    monkeypatch.setattr(source_health, "_pending", {})
    now = datetime.now(timezone.utc)
    async with maker() as session:
        series = Series(title="S")
        session.add(series)
        await session.flush()
        for days, number in ((0.5, 1), (3, 2), (20, 3), (60, 4)):
            session.add(Chapter(series_id=series.id, number=float(number), released_at=now - timedelta(days=days)))
        session.add(Chapter(series_id=series.id, number=9.0, released_at=now + timedelta(days=2)))  # future
        for event, src, days in (("grabbed", "mangadex", 0.2), ("imported", "mangadex", 0.3),
                                 ("imported", "weebcentral", 5), ("failed", "weebcentral", 5),
                                 ("failed", "weebcentral", 40)):
            session.add(HistoryEvent(event=event, source_name=src, created_at=now - timedelta(days=days)))
        session.add(SourceHealth(source_name="asura", calls=10, timeouts=2, consecutive_timeouts=0))
        await session.commit()

    source_health.record_pause("weebcentral", 10, "failing")
    source_health.record_pause("weebcentral", 10, "failing")
    source_health.record_pause("suwayomi", 10, "Suwayomi down")
    await source_health.flush()
    monkeypatch.setitem(tasks._source_retry_at, "weebcentral", float("inf"))

    async with maker() as session:
        activity = await performance._activity(session)
        sources = {s["source"]: s for s in await performance._sources(session)}
    assert activity["day"] == {"grabbed": 1, "imported": 1, "failed": 0, "released": 1}
    assert activity["week"] == {"grabbed": 1, "imported": 2, "failed": 1, "released": 2}
    assert activity["month"]["released"] == 3 and activity["month"]["failed"] == 1
    weeb = sources["weebcentral"]
    assert weeb["imported"] == 1 and weeb["failed"] == 1 and weeb["pauses"] == 2
    assert weeb["paused_minutes"] == 20 and weeb["paused_now"]
    assert sources["asura"]["timeouts"] == 2 and sources["asura"]["calls"] == 10
    assert sources["suwayomi"]["name"] == "Suwayomi (whole server)"
    assert list(sources)[0] == "weebcentral"  # most trouble first
