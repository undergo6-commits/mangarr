"""Fork: sources that keep timing out are pointed out on System → Status."""

from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import source_health
from mangarr.models import Base, SourceHealth


def row(name="slow", calls=0, timeouts=0, streak=0, age_days=1, series="X", timeout_days_ago=1):
    now = source_health.utcnow()
    return SourceHealth(
        source_name=name, calls=calls, timeouts=timeouts, consecutive_timeouts=streak,
        window_started_at=now - timedelta(days=age_days),
        last_timeout_at=now - timedelta(days=timeout_days_ago),
        last_timeout_series=series,
    )


def test_mostly_timing_out_is_suggested():
    [tip] = source_health.suggestions([row(calls=10, timeouts=9)], {"slow"})
    assert (tip.timeouts, tip.calls, tip.last_series) == (9, 10, "X")


def test_occasional_timeouts_and_too_few_requests_are_not():
    assert source_health.suggestions([row(calls=10, timeouts=3)], {"slow"}) == []
    assert source_health.suggestions([row(calls=3, timeouts=3)], {"slow"}) == []


def test_a_streak_is_suggested_even_with_a_good_week():
    [tip] = source_health.suggestions([row(calls=100, timeouts=6, streak=6)], {"slow"})
    assert tip.consecutive == 6


def test_disabled_sources_and_old_windows_are_ignored():
    assert source_health.suggestions([row(calls=10, timeouts=10)], set()) == []
    assert source_health.suggestions([row(calls=10, timeouts=10, age_days=8)], {"slow"}) == []


@pytest.fixture
async def maker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'h.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(source_health, "session_scope", made)
    source_health._pending.clear()
    yield made
    source_health._pending.clear()
    await engine.dispose()


async def test_results_are_buffered_then_saved(maker):
    for _ in range(4):
        source_health.record("slow", True, "009 Re:Cyborg")
    source_health.record("fast", False, "009 Re:Cyborg")
    async with maker() as session:
        assert await source_health.load(session) == []  # nothing written yet
    await source_health.flush()
    source_health.record("slow", True, "Dandadan")
    await source_health.flush()
    async with maker() as session:
        rows = {r.source_name: r for r in await source_health.load(session)}
    assert (rows["slow"].calls, rows["slow"].timeouts, rows["slow"].consecutive_timeouts) == (5, 5, 5)
    assert rows["slow"].last_timeout_series == "Dandadan"
    assert (rows["fast"].calls, rows["fast"].timeouts) == (1, 0)
    [tip] = source_health.suggestions(list(rows.values()), {"slow", "fast"})
    assert tip.source_name == "slow"


async def test_an_answer_ends_the_streak(maker):
    for timed_out in (True, True, True, False):
        source_health.record("flaky", timed_out)
    await source_health.flush()
    async with maker() as session:
        [state] = await source_health.load(session)
    assert state.consecutive_timeouts == 0 and state.timeouts == 3 and state.calls == 4


def test_an_expired_streak_is_not_suggested():
    # review M-24: not asked for over a week — no longer a current problem
    stale = row(calls=10, timeouts=6, streak=6, age_days=20, timeout_days_ago=9)
    assert source_health.suggestions([stale], {"slow"}) == []


async def test_failed_flush_keeps_the_newest_results_within_the_limit(maker, monkeypatch):
    # review M-23
    monkeypatch.setattr(source_health, "MAX_PENDING", 5)
    for i in range(4):
        source_health.record("slow", True, f"old {i}")

    def broken_scope():
        for i in range(3):  # results keep arriving while the flush fails
            source_health.record("slow", True, f"new {i}")
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(source_health, "session_scope", broken_scope)
    await source_health.flush()
    kept = [e.series for e in source_health._pending["slow"]]
    assert kept == ["old 2", "old 3", "new 0", "new 1", "new 2"]
