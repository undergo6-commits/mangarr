"""Fork (roadmap A-04): the 8-second qBittorrent sync runs only while
qBittorrent is enabled."""

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from mangarr.jobs import scheduler as sched


async def test_qbittorrent_sync_pauses_and_resumes(monkeypatch):
    s = AsyncIOScheduler()
    monkeypatch.setattr(sched, "scheduler", s)
    # how start() adds it while qBittorrent is off
    s.add_job(lambda: None, "interval", seconds=8, id="qbt_sync", next_run_time=None)
    s.start()
    try:
        assert s.get_job("qbt_sync").next_run_time is None
        sched.set_qbittorrent_sync(True)
        assert s.get_job("qbt_sync").next_run_time is not None
        sched.set_qbittorrent_sync(False)
        assert s.get_job("qbt_sync").next_run_time is None
    finally:
        s.shutdown(wait=False)
