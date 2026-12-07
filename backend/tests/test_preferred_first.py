"""The scheduled pass asks a series' preferred source first and the other
linked sources only when something calls for it."""

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.jobs import tasks
from mangarr.models import Base, Chapter, RootFolder, Series, SeriesSourceLink
from mangarr.sources.base import DirectSource, SourceChapter

DAY = 24 * 3600.0


class Src(DirectSource):
    def __init__(self, name, numbers, error=None):
        self.name = name
        self.numbers = numbers
        self.error = error
        self.list_calls = 0

    async def search_series(self, query):
        return []

    async def list_chapters(self, external_id):
        self.list_calls += 1
        if self.error:
            raise self.error
        return [SourceChapter(source_name=self.name, external_id=f"{self.name}-{n}", number=float(n))
                for n in self.numbers]

    async def get_pages(self, chapter_external_id):
        return []

    async def get_volume_map(self, external_id):
        return {}

    async def get_chapter_metadata(self, external_id):
        return []


class Clock:
    def __init__(self):
        self.now = 10_000_000.0

    def monotonic(self):
        return self.now


@pytest.fixture
async def db_session(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        (tmp_path / "library").mkdir()
        session.info["library"] = RootFolder(path=str(tmp_path / "library"))
        yield session
    await engine.dispose()


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(tasks, "time", clock)
    monkeypatch.setattr(tasks, "_link_retry_at", {})
    monkeypatch.setattr(tasks, "_source_retry_at", {}, raising=False)
    monkeypatch.setattr(tasks, "_full_check_at", {})
    monkeypatch.setattr(tasks, "_other_sources_memo", {})
    monkeypatch.setattr(tasks, "_folder_scan_at", {})
    return clock


async def _series(session, have=(1, 2), wanted=()):
    """A series linked to sources a (preferred) and b; `have` chapters are on
    disk, `wanted` are monitored and missing."""
    series = Series(title="Test", sort_title="test", root_folder=session.info["library"],
                    source_priority="a,b")
    for source in ("a", "b"):
        series.source_links.append(SeriesSourceLink(source_name=source, external_id=source))
    for n in have:
        series.chapters.append(Chapter(number=float(n), monitored=True, downloaded=True, file_path=f"/m/{n}"))
    for n in wanted:
        series.chapters.append(Chapter(number=float(n), monitored=True))
    session.add(series)
    await session.commit()
    return await tasks._load_series(session, series.id)


def _use(monkeypatch, *sources):
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources", lambda values: list(sources))


async def _pass(session, series, **kw):
    return await tasks.update_chapters(session, series, {}, {}, preferred_first=True, **kw)


async def test_other_sources_are_skipped_when_nothing_calls_for_them(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2]), Src("b", [1, 2])
    _use(monkeypatch, a, b)
    series = await _series(db_session)
    await _pass(db_session, series)  # first pass after a restart checks everything
    assert (a.list_calls, b.list_calls) == (1, 1)
    await _pass(db_session, series)
    assert (a.list_calls, b.list_calls) == (2, 1)


async def test_a_new_chapter_on_the_preferred_source_asks_everyone(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2]), Src("b", [1, 2])
    _use(monkeypatch, a, b)
    series = await _series(db_session)
    await _pass(db_session, series)
    a.numbers = [1, 2, 3]
    await _pass(db_session, series)
    assert (a.list_calls, b.list_calls) == (2, 2)


async def test_a_wanted_chapter_the_preferred_source_lacks_asks_others_once(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2]), Src("b", [1, 2, 3])
    _use(monkeypatch, a, b)
    series = await _series(db_session, wanted=(3,))
    await _pass(db_session, series)  # full
    await _pass(db_session, series)  # chapter 3 still missing from a: ask b
    assert b.list_calls == 2
    await _pass(db_session, series)  # nothing changed: not asked again
    assert b.list_calls == 2
    chapter3 = next(c for c in series.chapters if c.number == 3.0)
    assert chapter3.available_sources == "b"  # skipped source keeps its claim


async def test_every_source_is_asked_again_when_the_full_check_is_due(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2]), Src("b", [1, 2])
    _use(monkeypatch, a, b)
    series = await _series(db_session)
    await _pass(db_session, series)
    await _pass(db_session, series)
    assert b.list_calls == 1
    clock.now += tasks.FULL_SOURCE_CHECK_SECONDS + 1
    await _pass(db_session, series)
    assert b.list_calls == 2


async def test_a_failing_preferred_source_asks_the_others(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2], error=ValueError("unexpected payload")), Src("b", [1, 2])
    _use(monkeypatch, a, b)
    series = await _series(db_session)
    await _pass(db_session, series)
    await _pass(db_session, series)
    assert b.list_calls == 2


async def test_without_the_flag_every_source_is_asked(db_session, monkeypatch, clock):
    a, b = Src("a", [1, 2]), Src("b", [1, 2])
    _use(monkeypatch, a, b)
    series = await _series(db_session)
    for _ in range(2):
        await tasks.update_chapters(db_session, series, {}, {})
    assert (a.list_calls, b.list_calls) == (2, 2)


def _chapter(**kw):
    base = dict(monitored=True, excluded=False, downloaded=True, file_path="/m/1", available_sources=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_folder_scan_runs_for_changes_wanted_downloads_or_when_old(clock):
    series = SimpleNamespace(id=7, chapters=[_chapter()])
    assert tasks._folder_scan_needed(series, 0)  # never scanned
    tasks._folder_scan_at[7] = clock.now
    assert not tasks._folder_scan_needed(series, 0)
    assert tasks._folder_scan_needed(series, 2)  # chapters were added
    wanted = SimpleNamespace(id=7, chapters=[_chapter(downloaded=False, file_path="", available_sources="a")])
    assert tasks._folder_scan_needed(wanted, 0)  # something to download: adopt files first
    unavailable = SimpleNamespace(id=7, chapters=[_chapter(downloaded=False, file_path="")])
    assert not tasks._folder_scan_needed(unavailable, 0)
    clock.now += tasks.FOLDER_SCAN_SECONDS + 1
    assert tasks._folder_scan_needed(series, 0)
