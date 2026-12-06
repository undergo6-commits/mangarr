"""Fork: System → Sources report and the per-series automatic block."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import settings_service, source_report
from mangarr.models import (
    Base, Chapter, Download, DownloadKind, DownloadStatus, HistoryEvent, Series,
)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _series(session, title="Coppelion", chapters=8):
    series = Series(title=title, sort_title=title.lower())
    for n in range(1, chapters + 1):
        series.chapters.append(Chapter(number=float(n), monitored=True))
    session.add(series)
    await session.commit()
    return series


def _dl(series, chapter, source, status, error="", transient=False):
    return Download(
        series_id=series.id, chapter_id=chapter.id, kind=DownloadKind.DIRECT,
        source_name=source, status=status, error=error, transient_error=transient,
    )


NO_PAGES = "suwa-1 returned no pages for chapter {n}"


async def test_five_failures_in_a_row_block_the_source_for_that_series_only(session):
    coppelion = await _series(session)
    other = await _series(session, "Other")
    for ch in coppelion.chapters[:5]:
        session.add(_dl(coppelion, ch, "suwa-1", DownloadStatus.FAILED, NO_PAGES.format(n=ch.number)))
    queued = _dl(coppelion, coppelion.chapters[6], "suwa-1", DownloadStatus.QUEUED)
    session.add(queued)
    await session.commit()

    assert await source_report.maybe_block_for_series(session, coppelion.id, "suwa-1")

    await session.refresh(coppelion)
    await session.refresh(other)
    await session.refresh(queued)
    assert coppelion.blocked_sources == "suwa-1"
    assert other.blocked_sources in ("", None)
    assert queued.status == DownloadStatus.FAILED and queued.error == "removed by user"
    events = (await session.scalars(select(HistoryEvent))).all()
    assert [e.event for e in events] == ["source_blocked"]
    assert (coppelion.id, "suwa-1") in await source_report.auto_blocked(session)
    # already blocked: nothing more happens
    assert not await source_report.maybe_block_for_series(session, coppelion.id, "suwa-1")


@pytest.mark.parametrize("case", ["success_between", "transient", "same_chapter", "too_few", "duplicate"])
async def test_no_block_without_a_clear_pattern(session, case):
    series = await _series(session)
    chapters = series.chapters
    rows = []
    for i in range(5):
        ch = chapters[0] if case == "same_chapter" else chapters[i]
        error = NO_PAGES.format(n=ch.number)
        status = DownloadStatus.FAILED
        transient = False
        if case == "success_between" and i == 2:
            status, error = DownloadStatus.DONE, ""
        if case == "transient":
            transient = True
        if case == "duplicate":
            error = "duplicate pages rejected: chapter 2 has the same ordered page images"
        rows.append(_dl(series, ch, "suwa-1", status, error, transient))
    if case == "too_few":
        rows = rows[:4]
    session.add_all(rows)
    await session.commit()

    assert not await source_report.maybe_block_for_series(session, series.id, "suwa-1")


async def test_report_counts_and_failing_series(session, monkeypatch):
    monkeypatch.setitem(settings_service.DEFAULTS, "source_mangadex_enabled", "true")
    good = await _series(session, "Good")
    bad = await _series(session, "Bad")
    for ch in good.chapters[:3]:
        session.add(_dl(good, ch, "mangadex", DownloadStatus.DONE))
    for ch in bad.chapters[:2]:
        session.add(_dl(bad, ch, "mangadex", DownloadStatus.FAILED, "page 3 failed: HTTP 404"))
    session.add(_dl(bad, bad.chapters[2], "mangadex", DownloadStatus.FAILED, "removed by user"))
    await session.commit()

    values = await settings_service.get_all(session)
    stats = {s.name: s for s in await source_report.system_report(session, values)}

    mangadex = stats["mangadex"]
    assert (mangadex.ok, mangadex.failed) == (3, 2)
    assert mangadex.errors == [("Page failed: HTTP 404", 2)]
    assert [(s.title, s.failed, s.ok) for s in mangadex.failing_series] == [("Bad", 2, 0)]


@pytest.mark.parametrize("error,kind", [
    ("suwa-123 returned no pages for chapter 4.0", "No pages"),
    ("duplicate pages rejected: chapter 5 is a placeholder (1 page ...)", "Placeholder pages"),
    ("page 2 failed: Suwayomi page request returned HTTP 500", "Page failed: HTTP 500"),
    ("Client error '403 Forbidden' for url 'https://x'", "Source error: HTTP 403"),
    ("stalled: no page finished for 10 minutes", "Stalled"),
])
def test_error_kinds(error, kind):
    assert source_report.error_kind(error) == kind


# ---------------------------------------------------------- review V1.4

from datetime import datetime, timedelta, timezone  # noqa: E402


def _at(dl, when):
    dl.updated_at = when
    return dl


async def test_one_failure_after_unblock_does_not_reblock(session):
    """M-27: a manual unblock starts a fresh failure count."""
    series = await _series(session)
    now = datetime.now(timezone.utc)
    for ch in series.chapters[:4]:
        session.add(_at(_dl(series, ch, "suwa-1", DownloadStatus.FAILED, NO_PAGES.format(n=ch.number)),
                        now - timedelta(hours=2)))
    session.add(HistoryEvent(series_id=series.id, event=source_report.UNBLOCK_EVENT,
                             source_name="suwa-1", created_at=now - timedelta(hours=1)))
    ch = series.chapters[4]
    session.add(_at(_dl(series, ch, "suwa-1", DownloadStatus.FAILED, NO_PAGES.format(n=ch.number)), now))
    await session.commit()

    assert not await source_report.maybe_block_for_series(session, series.id, "suwa-1")


async def test_old_failures_do_not_count(session):
    """M-28: only failures in the last 7 days count."""
    series = await _series(session)
    old = datetime.now(timezone.utc) - timedelta(days=10)
    for ch in series.chapters[:5]:
        session.add(_at(_dl(series, ch, "suwa-1", DownloadStatus.FAILED, NO_PAGES.format(n=ch.number)), old))
    await session.commit()

    assert not await source_report.maybe_block_for_series(session, series.id, "suwa-1")


async def test_unblock_clears_automatic_block_report(session):
    """M-29: after an unblock the pair is no longer reported as auto-blocked."""
    series = await _series(session)
    now = datetime.now(timezone.utc)
    session.add(HistoryEvent(series_id=series.id, event=source_report.AUTO_BLOCK_EVENT,
                             source_name="suwa-1", created_at=now - timedelta(hours=2)))
    await session.commit()
    assert (series.id, "suwa-1") in await source_report.auto_blocked(session)

    source_report.note_unblocked(session, series.id, ["suwa-1"], "test")
    await session.commit()
    assert (series.id, "suwa-1") not in await source_report.auto_blocked(session)


async def test_unblocking_in_automation_is_recorded(session):
    """M-27: removing a source from the series' Automation block list counts
    as an unblock."""
    from mangarr.api.series import update_series
    from mangarr.schemas import SeriesUpdateIn

    series = await _series(session)
    series.blocked_sources = "mangadex,weebcentral"
    await session.commit()

    await update_series(series.id, SeriesUpdateIn(blocked_sources=["weebcentral"]), session)

    events = (await session.scalars(
        select(HistoryEvent).where(HistoryEvent.event == source_report.UNBLOCK_EVENT)
    )).all()
    assert [e.source_name for e in events] == ["mangadex"]


async def test_suwayomi_health_contacts_nothing_while_off(session, monkeypatch):
    """M-35."""
    from mangarr.api import source_report as api
    from mangarr.models import Setting

    session.add_all([Setting(key="suwayomi_url", value="http://suwayomi:4567"),
                     Setting(key="suwayomi_enabled", value="false")])
    await session.commit()

    def boom(*args, **kwargs):
        raise AssertionError("contacted Suwayomi while it is off")

    monkeypatch.setattr(api, "SuwayomiClient", boom)
    out = await api.suwayomi_health(False, session)
    assert out["error"] == "Suwayomi is off" and not out["reachable"]


@pytest.mark.parametrize("status,body,reachable", [
    (200, {"msg": "FlareSolverr is ready!", "version": "3.3"}, True),
    (200, {"hello": "world"}, False),
    (404, {"msg": "not found"}, False),
])
async def test_flaresolverr_check_needs_flaresolverr_itself(monkeypatch, status, body, reachable):
    """M-36: any HTTP answer is not enough."""
    import httpx

    from mangarr.api import source_report as api

    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    out = await api._flaresolverr("http://flaresolverr:8191")
    assert out["reachable"] is reachable
