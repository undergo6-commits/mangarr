"""PERF-08: System → Performance shows numbers Mangarr already collects."""

from __future__ import annotations

import httpx

from mangarr import request_stats
from mangarr.jobs import tracking


def test_task_run_times_keep_the_last_twenty():
    run = tracking.TaskRun()
    for seconds in range(25):
        run._started = 1.0
        run.finished()
        run.history[-1] = float(seconds)  # deterministic instead of the clock
    assert len(run.history) == tracking.HISTORY == 20
    assert not run.running and run.finished_at is not None


async def test_the_performance_endpoint(monkeypatch, tmp_path):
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
    data = await performance.performance(None)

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
