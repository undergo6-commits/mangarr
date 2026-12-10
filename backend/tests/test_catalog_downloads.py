"""Fork: Batch 2 — catalog-controlled series download only confirmed releases."""

from __future__ import annotations

from tests.test_catalog_reconcile import auto_split  # noqa: F401 (fixture)

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from mangarr import catalog_bridge
from mangarr.automation import chapter_is_wanted
from mangarr.catalog import review
from mangarr.jobs import tasks
from mangarr.models import Chapter, Download, HistoryEvent, RootFolder, Series, SeriesSourceLink
from mangarr.sources.base import DirectSource, SourceChapter
from tests.test_catalog_bridge import get_store, maker  # noqa: F401 (fixture)

TITLES = ["The Duel", "Aftermath", "A New Blade", "Into the Forest", "The Old Man",
          "Night Raid", "Broken Oath", "The Return"]


class Listing(DirectSource):
    def __init__(self, name, chapters):
        self.name = name
        self.chapters = chapters  # [(number, external_id, raw_label, title)]

    async def search_series(self, query):
        return []

    async def list_chapters(self, external_id):
        return [SourceChapter(source_name=self.name, external_id=ext, number=n, raw_label=raw, title=t)
                for n, ext, raw, t in self.chapters]

    async def get_pages(self, chapter_external_id):
        return []

    async def get_volume_map(self, external_id):
        return {}

    async def get_chapter_metadata(self, external_id):
        return []


def reference():  # numbers chapters 100-107, with names
    return Listing("a", [(100.0 + i, f"a{i}", str(100 + i), t) for i, t in enumerate(TITLES)])


def shifted():  # the same chapters, numbered one higher
    return Listing("b", [(101.0 + i, f"b{i}", None, f"Ep. {101 + i} - {t}") for i, t in enumerate(TITLES)])


@pytest.fixture
def sources(monkeypatch):
    current = {"list": [reference(), shifted()]}

    async def settings(session):
        return {}

    monkeypatch.setattr(tasks.registry, "apply_settings", settings)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: list(current["list"]))
    monkeypatch.setattr(tasks.registry, "series_direct_sources", lambda values, series: list(current["list"]))
    return current


async def make_series(maker, tmp_path, title="S"):  # noqa: F811
    library = tmp_path / "library"
    library.mkdir(exist_ok=True)
    async with maker() as session:
        series = Series(title=title, sort_title=title.lower(), root_folder=RootFolder(path=str(library)))
        for source in ("a", "b"):
            series.source_links.append(SeriesSourceLink(source_name=source, external_id=source))
        session.add(series)
        await session.commit()
        return series.id


async def load(session, series_id):
    return await session.scalar(
        select(Series).where(Series.id == series_id).options(
            selectinload(Series.chapters), selectinload(Series.source_links), selectinload(Series.root_folder)))


async def control(maker, series_id):  # noqa: F811
    async with maker() as session:
        series = await load(session, series_id)
        plan = await catalog_bridge.load_plan(series)
        result = catalog_bridge.sync_controlled(series, plan, chapter_is_wanted)
        series.catalog_controlled = True
        await session.commit()
        return result


def accept(series_uuid, kinds):
    store = get_store()
    for p in review.patterns(store, series_uuid):
        if p["kind"] in kinds:
            review.decide_pattern(store, series_uuid, p["key"], accept=True)


async def queued(maker):  # noqa: F811
    async with maker() as session:
        rows = (await session.execute(
            select(Chapter.number, Download.source_name, Download.payload)
            .join(Chapter, Chapter.id == Download.chapter_id))).all()
    return sorted(tuple(r) for r in rows)


async def test_offset_release_is_grabbed_for_its_real_chapter(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"offset"})  # only b's offset is confirmed
    result = await control(maker, series_id)
    assert result["created"] == len(TITLES)
    async with maker() as session:
        series = await load(session, series_id)
        assert await tasks.grab_missing_chapters(session, series, {}, only_monitored=False) == len(TITLES)
    grabs = await queued(maker)
    # a's releases aren't confirmed: every chapter comes from b, b's "Ep. 101" as chapter 100
    assert grabs[0] == (100.0, "b", "b0")
    assert {source for _, source, _ in grabs} == {"b"}


async def test_unconfirmed_preferred_source_falls_through_to_a_confirmed_one(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    uuid = collected["series_uuid"]
    accept(uuid, {"offset"})
    store = get_store()
    with store.read() as conn:
        a0 = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='a0'").fetchone()[0]
    review.map_release(store, a0, [{"label": "100"}])  # a (preferred) confirmed for chapter 100 only
    await control(maker, series_id)
    async with maker() as session:
        await tasks.grab_missing_chapters(session, await load(session, series_id), {}, only_monitored=False)
    grabs = dict(((n, (s, p)) for n, s, p in await queued(maker)))
    assert grabs[100.0] == ("a", "a0")
    assert grabs[101.0] == ("b", "b1")


async def test_chapter_only_confirmed_in_parts_is_combined_from_its_parts(maker, tmp_path, sources, auto_split):  # noqa: F811
    sources["list"] = [Listing("a", [(3.1, "p1", "3.1", "Chapter 3.1"), (3.2, "p2", "3.2", "Chapter 3.2")]),
                       Listing("b", [])]
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"split"})
    result = await control(maker, series_id)
    assert result["held"] == []
    async with maker() as session:
        series = await load(session, series_id)
        plan = await catalog_bridge.load_plan(series)
        assert [ps.release_ids for ps in plan.chapters["3"].part_sets] == [["p1", "p2"]]
        assert await tasks.grab_missing_chapters(session, series, {}, only_monitored=False) == 1
        numbers = {c.number for c in (await load(session, series_id)).chapters}
    assert numbers == {3.0}
    # one download for chapter 3, made of both parts in order
    assert await queued(maker) == [(3.0, "a", 'parts:["p1", "p2"]')]
    async with maker() as session:
        series = await load(session, series_id)
        chapter = series.chapters[0]
        assert await catalog_bridge.install_problem(series, chapter, "a", 'parts:["p1", "p2"]') is None
        assert await catalog_bridge.install_problem(series, chapter, "a", 'parts:["p2", "p1"]')


async def test_a_whole_release_beats_combining_parts(maker, tmp_path, sources, auto_split):  # noqa: F811
    sources["list"] = [Listing("a", [(3.1, "p1", "3.1", "Chapter 3.1"), (3.2, "p2", "3.2", "Chapter 3.2")]),
                       Listing("b", [(3.0, "w3", "3", "Chapter 3")])]
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"split", "agree"})
    store = get_store()
    with store.read() as conn:
        w3 = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='w3'").fetchone()[0]
    review.map_release(store, w3, [{"label": "3"}])
    await control(maker, series_id)
    async with maker() as session:
        await tasks.grab_missing_chapters(session, await load(session, series_id), {}, only_monitored=False)
    assert await queued(maker) == [(3.0, "b", "w3")]


async def test_no_catalog_means_no_grabs_not_legacy_matching(maker, tmp_path, sources, monkeypatch):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"offset"})
    await control(maker, series_id)

    async def broken(series):
        raise catalog_bridge.CatalogUnavailable("disk gone")

    monkeypatch.setattr(catalog_bridge, "load_plan", broken)
    async with maker() as session:
        assert await tasks.grab_missing_chapters(session, await load(session, series_id), {}, only_monitored=False) == 0


async def test_changed_mapping_holds_the_install(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"offset"})
    await control(maker, series_id)
    async with maker() as session:
        series = await load(session, series_id)
        chapter = next(c for c in series.chapters if c.number == 100.0)
        assert await catalog_bridge.install_problem(series, chapter, "b", "b0") is None
    store = get_store()
    with store.read() as conn:
        b0 = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='b0'").fetchone()[0]
    review.map_release(store, b0, [{"label": "104"}])  # you changed your mind meanwhile
    problem = await catalog_bridge.install_problem(series, chapter, "b", "b0")
    assert problem and problem.startswith(catalog_bridge.CATALOG_HOLD) and "104" in problem


async def test_controlled_refresh_adds_only_confirmed_chapters(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"offset"})
    await control(maker, series_id)
    sources["list"] = [reference(), Listing("b", shifted().chapters + [(150.0, "b50", None, "Ep. 150")])]
    async with maker() as session:
        series = await load(session, series_id)
        await tasks.update_chapters(session, series, {"catalog_enabled": "true"}, {})
        numbers = sorted(c.number for c in (await load(session, series_id)).chapters)
    assert numbers == [100.0 + i for i in range(len(TITLES))]  # no unconfirmed 150, no 108


async def test_legacy_series_grab_notes_catalog_disagreement(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        await tasks.update_chapters(session, series, {}, {})  # legacy rows: 100-108
    await catalog_bridge.collect_series(series_id)
    sources["list"] = [shifted()]  # only b serves: its 101 is really 100
    async with maker() as session:
        series = await load(session, series_id)
        await tasks.grab_missing_chapters(session, series, {"catalog_enabled": "true"}, only_monitored=False)
        warnings = (await session.scalars(
            select(HistoryEvent.detail).where(HistoryEvent.event == "catalog_warning"))).all()
    assert any("catalog says it is chapter 100" in w for w in warnings)


async def test_controlled_series_skips_automatic_torrents(maker, tmp_path, sources, monkeypatch):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    accept(collected["series_uuid"], {"offset"})
    await control(maker, series_id)
    monkeypatch.setattr(tasks.registry, "enabled_torrent_indexers", lambda values: ["x"])
    async with maker() as session:
        series = await load(session, series_id)
        assert await tasks.auto_grab_best_torrent(session, series, {"qbittorrent_enabled": "true"}) is None


async def test_rows_remember_how_they_were_linked(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    async with maker() as session:  # a chapter you already had before the catalog
        series = await load(session, series_id)
        series.chapters.append(Chapter(number=100.0, monitored=True, downloaded=True, file_path="x.cbz"))
        await session.commit()
    collected = await catalog_bridge.collect_series(series_id)
    assert collected["outcome"] == "complete"
    accept(collected["series_uuid"], {"offset"})
    await control(maker, series_id)
    async with maker() as session:
        series = await load(session, series_id)
        links = {c.number: c.catalog_link for c in series.chapters}
        assert links[100.0] == catalog_bridge.LINK_NUMBER
        assert {v for n, v in links.items() if n != 100.0} == {catalog_bridge.LINK_CREATED}
        assert catalog_bridge.file_links(series)["files_by_number"] == 1


# ------------------------------------------------------------ Batch 3

async def _job_done():
    import asyncio

    for _ in range(500):  # the action, then the recount it starts
        if not catalog_bridge.job_progress()["running"] and not catalog_bridge.overview()["computing"]:
            return catalog_bridge.job_progress()
        await asyncio.sleep(0.02)
    raise AssertionError("bulk action didn't finish")


def _row(series_id):
    return next(r for r in catalog_bridge.overview()["series"] if r["id"] == series_id)


async def _recount():
    """A recount that reflects everything up to now (one may still be
    running after a bulk action: then another follows it)."""
    import asyncio

    await catalog_bridge.refresh_overview()
    for _ in range(500):
        if not catalog_bridge.overview()["computing"]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("recount didn't finish")


async def test_library_overview_and_bulk_actions(maker, tmp_path, sources):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        series.mangaupdates_id = 77  # a matched identity
        series.chapters.append(Chapter(number=1.1, monitored=True))  # old numbering
        await session.commit()
    collected = await catalog_bridge.collect_series(series_id)
    await catalog_bridge.refresh_overview()
    row = _row(series_id)
    assert row["agree"] and row["state"] == "needs_review" and not row["bulk_ok"]
    assert row["leftovers"] == []  # only managed series have leftovers

    # accept where all sites agree: only if unchanged since the preview
    catalog_bridge.start_job("agree", [{"series_id": series_id, "expected": row["agree"]["count"] + 1}])
    done = await _job_done()
    assert done["ok"] == 0 and done["skipped_count"] == 1
    catalog_bridge.start_job("agree", [{"series_id": series_id, "expected": row["agree"]["count"]}])
    assert (await _job_done())["ok"] == 1

    # switching picks only fully ready series
    catalog_bridge.start_job("control", [series_id])
    done = await _job_done()
    assert done["ok"] == 0 and "not fully ready" in done["skipped"][0]["reason"]
    accept(collected["series_uuid"], {"offset"})
    await _recount()
    assert _row(series_id)["bulk_ok"], _row(series_id)["reasons"]
    catalog_bridge.start_job("control", [series_id])
    assert (await _job_done())["ok"] == 1
    assert _row(series_id)["controlled"] and _row(series_id)["leftovers"] == ["1.1"]

    # leftovers: excluded, not deleted, and logged
    catalog_bridge.start_job("leftovers", [series_id])
    assert (await _job_done())["ok"] == 1
    async with maker() as session:
        series = await load(session, series_id)
        old = next(c for c in series.chapters if c.number == 1.1)
        assert old.excluded and not old.monitored
        events = (await session.scalars(select(HistoryEvent.event).where(
            HistoryEvent.series_id == series_id))).all()
    assert "catalog_leftovers" in events and "catalog_control" in events
    assert _row(series_id)["leftovers"] == []
