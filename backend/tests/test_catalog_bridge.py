"""Fork: chapter refreshes feed the catalog without changing anything else."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import catalog_bridge, db, settings_service
from mangarr.catalog import queries
from mangarr.catalog.service import Catalog, set_catalog
from mangarr.jobs import tasks
from mangarr.models import Base, RootFolder, Series, SeriesSourceLink
from mangarr.sources.base import DirectSource, SourceChapter
from mangarr.sources.suwayomi import chapters_from_nodes


class Src(DirectSource):
    def __init__(self, name, labels, error=None):
        self.name = name
        self.labels = labels
        self.error = error

    async def search_series(self, query):
        return []

    async def list_chapters(self, external_id):
        if self.error:
            raise self.error
        return [SourceChapter(source_name=self.name, external_id=f"{self.name}-{label}",
                              number=float(label), raw_label=label, title=f"Chapter {label}")
                for label in self.labels]

    async def get_pages(self, chapter_external_id):
        return []

    async def get_volume_map(self, external_id):
        return {}

    async def get_chapter_metadata(self, external_id):
        return []


@pytest.fixture
async def maker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scope():
        async with maker() as session:
            yield session

    monkeypatch.setattr(db, "session_scope", scope)
    catalog = Catalog(tmp_path / "catalog", wal=True)
    set_catalog(catalog)
    (tmp_path / "library").mkdir()
    yield maker
    set_catalog(None)
    await engine.dispose()


async def _series(session, tmp_path, title):
    series = Series(title=title, sort_title=title.lower(),
                    root_folder=RootFolder(path=str(tmp_path / "library" / title)))
    for source in ("a", "b"):
        series.source_links.append(SeriesSourceLink(source_name=source, external_id=source))
    session.add(series)
    await session.commit()
    return await tasks._load_series(session, series.id)


def _rows(chapters):
    return sorted((c.number, c.monitored, c.available_sources, c.title, c.excluded, c.file_path)
                  for c in chapters)


def test_catalog_is_off_by_default():
    assert settings_service.DEFAULTS["catalog_enabled"] == "false"
    assert not catalog_bridge.enabled(dict(settings_service.DEFAULTS))


async def test_catalog_off_records_nothing(maker, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(catalog_bridge, "schedule", lambda *a: calls.append(a))
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources",
                        lambda values: [Src("a", ["1", "2"]), Src("b", ["1"])])
    async with maker() as session:
        series = await _series(session, tmp_path, "Off")
        await tasks.update_chapters(session, series, {}, {})
    assert calls == []


async def test_catalog_on_changes_no_operational_rows(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources",
                        lambda values: [Src("a", ["1", "2", "2.5"]), Src("b", ["1", "3"])])
    async with maker() as session:
        off = await _series(session, tmp_path, "Off")
        on = await _series(session, tmp_path, "On")
        await tasks.update_chapters(session, off, {}, {})
        await tasks.update_chapters(session, on, {"catalog_enabled": "true"}, {})
    await catalog_bridge.drain()
    async with maker() as session:
        off = await tasks._load_series(session, off.id)
        on = await tasks._load_series(session, on.id)
        assert _rows(off.chapters) == _rows(on.chapters)
        assert all(c.canonical_uuid is None for c in on.chapters)
        assert off.catalog_uuid is None
        assert on.catalog_uuid  # link written after the catalog record
    matrix = queries.series_matrix(get_store(), on.catalog_uuid)
    assert [r["label"] for r in matrix["rows"]] == ["1", "2", "2.5", "3"]
    assert {c["provider"] for c in matrix["columns"]} == {"a", "b"}


async def test_failed_source_is_recorded_as_failed(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources",
                        lambda values: [Src("a", ["1"]), Src("b", [], error=RuntimeError("down"))])
    async with maker() as session:
        series = await _series(session, tmp_path, "Fail")
        await tasks.update_chapters(session, series, {"catalog_enabled": "true"}, {})
    await catalog_bridge.drain()
    with get_store().read() as conn:
        outcomes = dict(conn.execute(
            "SELECT ps.provider_key, o.outcome FROM catalog_observations o"
            " JOIN catalog_provider_series ps ON ps.id=o.provider_series_id").fetchall())
    assert outcomes == {"a": "complete", "b": "failed"}


async def test_catalog_failure_never_breaks_the_refresh(maker, tmp_path, monkeypatch):
    def broken(*args):
        raise RuntimeError("catalog exploded")

    monkeypatch.setattr(catalog_bridge, "provider_obs", broken)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1"])])
    async with maker() as session:
        series = await _series(session, tmp_path, "Broken")
        added = await tasks.update_chapters(session, series, {"catalog_enabled": "true"}, {})
    assert added == 1


async def test_link_write_is_retried_without_duplicates(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1"])])
    async with maker() as session:
        series = await _series(session, tmp_path, "Retry")
        await tasks.update_chapters(session, series, {"catalog_enabled": "true"}, {})
    await catalog_bridge.drain()
    async with maker() as session:
        row = await session.get(Series, series.id)
        first = row.catalog_uuid
        row.catalog_uuid = None  # as if the link write had failed
        await session.commit()
        series = await tasks._load_series(session, series.id)
        await tasks.update_chapters(session, series, {"catalog_enabled": "true"}, {})
    await catalog_bridge.drain()
    async with maker() as session:
        assert (await session.get(Series, series.id)).catalog_uuid == first
    assert queries.status(get_store())["series"] == 1


def test_suwayomi_keeps_the_listed_name_and_no_invented_label():
    chapters = chapters_from_nodes("suwa-1", [
        {"id": 7, "name": "Ep. 101 - The Duel", "chapterNumber": 101.0, "sourceOrder": 0},
    ])
    assert chapters[0].raw_name == "Ep. 101 - The Duel"
    assert chapters[0].raw_label is None
    assert chapters[0].provider_order == 0


def test_provider_obs_marks_cached_lists():
    link = SeriesSourceLink(source_name="a", external_id="x", external_title="", external_url="")
    chapter = SourceChapter(source_name="a", external_id="c1", number=1.0, raw_label="1")
    obs = catalog_bridge.provider_obs("a", link, [chapter], None, cached=True)
    assert obs.outcome == "cached" and obs.releases[0].raw_label == "1"
    assert catalog_bridge.provider_obs("a", link, None, tasks.SourceCoolingDown("x"), cached=False) is None


def get_store():
    from mangarr.catalog.service import get_catalog

    return get_catalog().store


async def _wait_backfill():
    import asyncio

    for _ in range(200):
        if not catalog_bridge.backfill_progress()["running"]:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("backfill did not finish")


async def test_backfill_collects_series_and_clears_its_queue(maker, tmp_path, monkeypatch):
    async def settings(session):
        return {}

    monkeypatch.setattr(tasks.registry, "apply_settings", settings)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1", "2"])])
    monkeypatch.setattr(catalog_bridge, "BACKFILL_PAUSE", 0)
    async with maker() as session:
        first = await _series(session, tmp_path, "One")
        second = await _series(session, tmp_path, "Two")
    progress = await catalog_bridge.start_backfill("missing")
    assert progress["total"] == 2
    await _wait_backfill()
    await catalog_bridge.drain()
    async with maker() as session:
        assert (await session.get(Series, first.id)).catalog_uuid
        assert (await session.get(Series, second.id)).catalog_uuid
    assert catalog_bridge.backfill_progress()["remaining_saved"] == 0
    # nothing left to collect in "missing" mode
    assert (await catalog_bridge.start_backfill("missing"))["total"] == 0
    await _wait_backfill()


async def test_identity_decision_is_recorded_and_linked(maker, tmp_path):
    async with maker() as session:
        series = await _series(session, tmp_path, "Ident")
        series.mangaupdates_id = 222
        await session.commit()
        catalog_bridge.identity_decision(series, "mangaupdates", 222, replaced={"mangaupdates": 111})
    await catalog_bridge.drain()
    async with maker() as session:
        uuid = (await session.get(Series, series.id)).catalog_uuid
    assert uuid
    with get_store().read() as conn:
        ids = dict(((n, v), ver) for n, v, ver in conn.execute(
            "SELECT namespace, external_id, verification FROM catalog_external_ids"))
    assert ids[("mangaupdates", "222")] == "manual"
    assert ids[("mangaupdates", "111")] == "rejected"


# ------------------------------------------------------------ Batch 2.5

def test_provider_obs_keeps_every_listed_id():
    link = SeriesSourceLink(source_name="a", external_id="x", external_title="", external_url="")
    picked = SourceChapter(source_name="a", external_id="g2", number=1.0, raw_label="1")
    other = SourceChapter(source_name="a", external_id="g1", number=1.0, raw_label="1")
    obs = catalog_bridge.provider_obs("a", link, [picked], None, cached=False, raw=[other, picked])
    assert [r.external_release_id for r in obs.releases] == ["g2"]
    assert obs.present_ids == frozenset({"g1", "g2"})


async def test_linked_series_still_counts_as_not_collected(maker, tmp_path, monkeypatch):
    async def settings(session):
        return {}

    monkeypatch.setattr(tasks.registry, "apply_settings", settings)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1"])])
    monkeypatch.setattr(catalog_bridge, "BACKFILL_PAUSE", 0)
    async with maker() as session:
        series = await _series(session, tmp_path, "Linked")
        row = await session.get(Series, series.id)
        row.catalog_uuid = "linked-by-a-refresh"
        await session.commit()
    assert (await catalog_bridge.start_backfill("missing"))["total"] == 1
    await _wait_backfill()


async def test_failed_and_partial_collections_are_saved_for_retry(maker, tmp_path, monkeypatch):
    async def settings(session):
        return {}

    broken = Src("b", ["1"], error=RuntimeError("site down"))
    monkeypatch.setattr(tasks.registry, "apply_settings", settings)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1"]), broken])
    monkeypatch.setattr(catalog_bridge, "BACKFILL_PAUSE", 0)
    async with maker() as session:
        first = await _series(session, tmp_path, "One")
        second = await _series(session, tmp_path, "Two")
    await catalog_bridge.start_backfill("missing")
    await _wait_backfill()
    progress = catalog_bridge.backfill_progress()
    assert progress["failed"] == 2 and progress["failed_saved"] == 2
    assert progress["remaining_saved"] == 0
    # partial collections stay "missing" too
    assert (await catalog_bridge.start_backfill("missing"))["total"] == 2
    await _wait_backfill()
    # the site is back: retry clears the list
    broken.error = None
    tasks._source_retry_at.clear()
    assert (await catalog_bridge.start_backfill("retry"))["total"] == 2
    await _wait_backfill()
    assert catalog_bridge.backfill_progress()["failed_saved"] == 0
    async with maker() as session:
        uuid = (await session.get(Series, first.id)).catalog_uuid
    from mangarr.catalog.readiness import collected_complete

    assert uuid in collected_complete(get_store())
    assert second.id


async def test_no_chapters_found_is_an_answer_not_a_failure(maker, tmp_path, monkeypatch):
    async def settings(session):
        return {}

    empty = Src("b", ["1"], error=RuntimeError("Suwayomi: Exception while fetching data: No chapters found"))
    monkeypatch.setattr(tasks.registry, "apply_settings", settings)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: [Src("a", ["1"]), empty])
    async with maker() as session:
        series = await _series(session, tmp_path, "Empty on b")
    result = await catalog_bridge.collect_series(series.id)
    assert result["outcome"] == "complete"
