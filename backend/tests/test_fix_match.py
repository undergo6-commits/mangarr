"""Fork: "Fix match" — point a series at another metadata entry."""

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.api import series as series_api
from mangarr.models import Base, Chapter, HistoryEvent, Series, SeriesSourceLink


@pytest.fixture
async def session(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    refreshed = []

    async def fake_refresh(series_id, **kwargs):
        refreshed.append((series_id, kwargs))

    monkeypatch.setattr(series_api, "refresh_series_full", fake_refresh)
    checked = []

    async def fake_check(force_ids=None, **kwargs):
        checked.append(force_ids)

    from mangarr import catalog_identity

    monkeypatch.setattr(catalog_identity, "check_pending", fake_check)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.info["refreshed"] = refreshed
        yield s
    series_api.REFRESHING.clear()
    await engine.dispose()


async def _parasite(session):
    series = Series(title="Parasite", sort_title="parasite", mangaupdates_id=51616751314,
                    alt_titles="Parasite B")
    for n in range(1, 8):
        series.chapters.append(Chapter(number=float(n), downloaded=True, file_path=f"/m/{n}.cbz"))
    series.chapters.append(Chapter(number=8.0))  # from the wrong entry, no file
    series.source_links.append(SeriesSourceLink(source_name="atsumaru", external_id="x",
                                                external_title="Parasyte"))
    session.add(series)
    await session.commit()
    return series


async def test_rematch_switches_entry_and_clears_links_and_empty_chapters(session):
    series = await _parasite(session)

    out = await series_api.fix_series_match(
        series.id, series_api.SeriesMatchIn(provider="mangaupdates", provider_id="50302817858"),
        session,
    )
    await asyncio.sleep(0)  # let the refresh task start

    assert out == {"status": "refreshing", "removed_links": 1, "removed_chapters": 1}
    fresh = await session.scalar(select(Series).where(Series.id == series.id))
    await session.refresh(fresh, ["source_links", "chapters"])
    assert fresh.mangaupdates_id == 50302817858 and fresh.anilist_id is None
    assert fresh.alt_titles == ""
    assert fresh.source_links == []
    assert sorted(c.number for c in fresh.chapters) == [float(n) for n in range(1, 8)]
    assert [e.event for e in (await session.scalars(select(HistoryEvent))).all()] == ["rematched"]
    assert session.info["refreshed"] == [(series.id, {"force_scan": True})]


async def test_rematch_can_keep_links_and_chapters(session):
    series = await _parasite(session)
    out = await series_api.fix_series_match(
        series.id,
        series_api.SeriesMatchIn(provider="anilist", provider_id="30019",
                                 relink_sources=False, remove_missing_chapters=False),
        session,
    )
    assert (out["removed_links"], out["removed_chapters"]) == (0, 0)
    fresh = await session.scalar(select(Series).where(Series.id == series.id))
    assert (fresh.anilist_id, fresh.mangaupdates_id) == (30019, None)


async def test_rematch_refuses_an_entry_another_series_has(session):
    series = await _parasite(session)
    session.add(Series(title="Parasyte", sort_title="parasyte", mangaupdates_id=50302817858))
    await session.commit()
    with pytest.raises(HTTPException) as err:
        await series_api.fix_series_match(
            series.id,
            series_api.SeriesMatchIn(provider="mangaupdates", provider_id="50302817858"),
            session,
        )
    assert err.value.status_code == 409 and "Parasyte" in err.value.detail


@pytest.mark.parametrize("provider,pid", [("viz", "1"), ("mangaupdates", "abc")])
async def test_rematch_validates_input(session, provider, pid):
    series = await _parasite(session)
    with pytest.raises(HTTPException) as err:
        await series_api.fix_series_match(
            series.id, series_api.SeriesMatchIn(provider=provider, provider_id=pid), session,
        )
    assert err.value.status_code == 422


async def test_candidates_carry_chapter_counts_and_highest_owned(session, monkeypatch):
    from mangarr.metadata import mangaupdates as mu_module
    from mangarr.metadata.base import SeriesMetadata
    from mangarr.schemas import MetadataResult

    series = await _parasite(session)

    async def fake_results(_session, provider, query, limit=20):
        return [MetadataResult(provider="mangaupdates", provider_id="50302817858", title="Kiseijuu",
                               alt_titles=[], description="", status="unknown", year=None,
                               cover_url="", genres=[], total_chapters=None, total_volumes=None)]

    async def fake_get(provider_id):
        return SeriesMetadata(provider="mangaupdates", provider_id=provider_id, title="Kiseijuu",
                              alt_titles=["Parasyte"], description="", status="completed",
                              year=1988, cover_url="", genres=[], total_chapters=64,
                              total_volumes=10)

    monkeypatch.setattr("mangarr.api.search.metadata_results", fake_results)
    monkeypatch.setattr(mu_module.provider, "get_series", fake_get)

    out = await series_api.match_candidates(series.id, "Parasyte", "mangaupdates", session)

    assert out["highest_owned"] == 7.0
    [r] = out["results"]
    assert (r["total_chapters"], r["total_volumes"], r["year"]) == (64, 10, 1988)
    assert r["alt_titles"] == ["Parasyte"]
