"""Fork: automatic identity check (MangaBaka + Kavita)."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import catalog_identity as ci
from mangarr import match_check
from mangarr.models import Base, Chapter, Series, SeriesSourceLink

MU_RIGHT = 44280046645   # Past Life Returner (aka Reincarnator)
MU_WRONG = 59619220568   # Past Life Regressor, a cancelled 29-chapter series


def _record(mb_id, title, mu, titles=(), chapters="181", state="active", merged_with=None):
    return {
        "id": mb_id, "state": state, "merged_with": merged_with, "title": title,
        "native_title": "", "romanized_title": "",
        "secondary_titles": {"unknown": [{"title": t} for t in titles]},
        "type": "manhwa", "year": 2022, "status": "releasing",
        "total_chapters": chapters, "final_volume": None,
        "source": {"manga_updates": {"id": ci.to_base36(mu)}, "anilist": {"id": 160001}},
        "publishers": [{"name": "Tapas", "type": "English"}],
    }


def _catalog(records, by_mu):
    """A MangaBaka double served through httpx's MockTransport."""
    def handler(request):
        path = request.url.path
        if path.startswith("/v1/source/manga-updates/"):
            mu = int(path.rsplit("/", 1)[1], 36)
            return httpx.Response(200, json={"data": {"series": [{"id": i} for i in by_mu.get(mu, [])]}})
        if path.startswith("/v1/series/"):
            mb_id = int(path.rsplit("/", 1)[1])
            if mb_id not in records:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"data": records[mb_id]})
        return httpx.Response(500)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=ci.API)
    return ci.MangaBaka(client, interval=0)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _series(session, mu, folder="Reincarnator", owned=162, title="Past Life Returner"):
    series = Series(title=title, sort_title=title.lower(), mangaupdates_id=mu,
                    folder_name=folder, total_chapters=161,
                    alt_titles="Past Life Regressor\nReincarnator")
    for n in range(1, owned + 1, 40):
        series.chapters.append(Chapter(number=float(n), downloaded=True, file_path=f"/m/{n}"))
    series.source_links.append(SeriesSourceLink(source_name="asura", external_id="x",
                                                external_title="Reincarnator"))
    session.add(series)
    await session.commit()
    return series


# --------------------------------------------------------------- pieces

def test_base36_round_trip():
    assert ci.to_base36(MU_RIGHT) == ci.to_base36(MU_RIGHT).lower()
    assert ci.from_base36(ci.to_base36(MU_RIGHT)) == MU_RIGHT
    assert ci.from_base36("ugf5dzu") == int("ugf5dzu", 36)
    assert ci.from_base36("") is None and ci.from_base36(None) is None
    with pytest.raises(ValueError):
        ci.to_base36(0)


def test_record_titles_flattens_secondary_titles():
    record = _record(1, "Past Life Returner", MU_RIGHT, titles=["Reincarnator", "Jeongsaengja"])
    record["secondary_titles"]["ko"] = ["전생자"]
    assert ci.record_titles(record) == ["Past Life Returner", "Reincarnator", "Jeongsaengja", "전생자"]


@pytest.mark.parametrize("ids,kavita,user,problems,expected", [
    ([1], 1, False, [], ci.CONFIRMED),            # both agree
    ([1], None, False, [], ci.CONFIRMED),         # MangaBaka only, files fit
    ([1], None, False, ["too few"], ci.UNVERIFIED),  # MangaBaka only, files don't fit
    ([1], 2, False, [], ci.CONFLICT),             # Kavita disagrees
    ([1], 2, True, [], ci.CONFIRMED),             # ...but you confirmed it
    ([1, 2], None, False, [], ci.REVIEW),         # MangaBaka has two records
    ([], 3, False, [], ci.UNVERIFIED),            # not in MangaBaka
    ([], None, False, [], ci.UNVERIFIED),
])
def test_decide(ids, kavita, user, problems, expected):
    state, reason = ci.decide(catalog_ids=ids, kavita_catalog_id=kavita,
                              user_confirmed=user, problems=problems)
    assert state == expected and reason


def test_needs_check_follows_entry_and_age():
    now = datetime.now(timezone.utc)
    s = SimpleNamespace(mangaupdates_id=5, anilist_id=None, identity_key="mangaupdates:5",
                        identity_state="confirmed", identity_checked_at=now)
    assert not ci.needs_check(s, now)
    assert ci.needs_check(SimpleNamespace(**{**vars(s), "identity_key": "mangaupdates:4"}), now)
    assert ci.needs_check(SimpleNamespace(**{**vars(s), "identity_state": ""}), now)
    assert ci.needs_check(s, now + ci.RECHECK_AFTER + timedelta(days=1))
    assert not ci.needs_check(SimpleNamespace(**{**vars(s), "mangaupdates_id": None,
                                                 "anilist_id": 9}), now)


# --------------------------------------------------------------- check

async def test_wrong_match_conflicts_with_kavita_and_offers_its_entry(session, monkeypatch):
    series = await _series(session, MU_WRONG, title="Past Life Regressor")
    catalog = _catalog(
        {7: _record(7, "Past Life Regressor", MU_WRONG, chapters="29"),
         8: _record(8, "Past Life Returner", MU_RIGHT, titles=["Reincarnator"])},
        {MU_WRONG: [7], MU_RIGHT: [8]},
    )

    async def kavita_says(*args, **kwargs):
        return {"series_id": 4950, "mangabaka_id": 8}

    monkeypatch.setattr(ci, "kavita_match", kavita_says)
    state = await ci.check_series(session, series, catalog, kavita=object(), values={})
    await session.commit()

    assert state == ci.CONFLICT and series.mangabaka_id is None
    reasons = match_check.identity_reasons(series)
    assert reasons and "Past Life Returner" in reasons[0] and str(MU_RIGHT) in reasons[0]
    assert match_check.kavita_candidate(series)["mangaupdates_id"] == MU_RIGHT
    suspect = match_check.suspect_of(series, 162.0, [("asura", "Reincarnator")])
    assert suspect is not None and suspect.kavita_match["mangaupdates_id"] == MU_RIGHT


async def test_right_match_is_confirmed_and_brings_its_names(session):
    series = await _series(session, MU_RIGHT)
    catalog = _catalog({8: _record(8, "Past Life Returner", MU_RIGHT, titles=["Reincarnator", "전생자"])},
                       {MU_RIGHT: [8]})

    state = await ci.check_series(session, series, catalog)  # no Kavita configured
    await session.commit()

    assert state == ci.CONFIRMED and series.mangabaka_id == 8
    assert series.identity_key == f"mangaupdates:{MU_RIGHT}"
    assert "전생자" in ci.extra_titles(series)
    assert json.loads(series.identity_detail)["catalog"]["english_publishers"] == ["Tapas"]


async def test_files_that_dont_fit_stay_unverified_without_kavita(session):
    series = await _series(session, MU_WRONG, title="Past Life Regressor", folder="Reincarnator")
    series.total_chapters = 29
    series.alt_titles = ""
    catalog = _catalog({7: _record(7, "Past Life Regressor", MU_WRONG, chapters="29")}, {MU_WRONG: [7]})

    assert await ci.check_series(session, series, catalog) == ci.UNVERIFIED
    assert series.mangabaka_id is None


async def test_merged_record_is_followed(session):
    series = await _series(session, MU_RIGHT)
    catalog = _catalog(
        {5: _record(5, "Old", MU_RIGHT, state="merged", merged_with=8),
         8: _record(8, "Past Life Returner", MU_RIGHT, titles=["Reincarnator"])},
        {MU_RIGHT: [5]},
    )
    assert await ci.check_series(session, series, catalog) == ci.CONFIRMED
    assert series.mangabaka_id == 8


async def test_rate_limit_stops_without_changing_the_series(session):
    series = await _series(session, MU_RIGHT)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429)))
    catalog = ci.MangaBaka(client, interval=0)

    with pytest.raises(ci.CatalogUnavailable):
        await ci.check_series(session, series, catalog)
    assert series.identity_state == "" and catalog.limited
    with pytest.raises(ci.CatalogUnavailable):
        await catalog.ids_for_mangaupdates(MU_RIGHT)  # no second request once limited
