"""Fork: the Unmatched list maps every ticked file in one request."""

import zipfile

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy import select

from mangarr.api.library import map_file_numbers
from mangarr.models import Base, Chapter, RootFolder, Series
from mangarr.schemas import FileMapNumberIn, FileMapNumbersIn


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


def _cbz(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("001.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    return path


async def _setup(db_session, tmp_path, *chapters):
    folder = tmp_path / "Test Series"
    folder.mkdir()
    series = Series(title="Test Series", sort_title="test series",
                    root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series")
    series.chapters = list(chapters)
    db_session.add(series)
    await db_session.commit()
    return series, folder


async def _chapters(db_session, series_id):
    db_session.expire_all()
    series = await db_session.scalar(
        select(Series).where(Series.id == series_id).options(selectinload(Series.chapters)))
    return {c.number: c for c in series.chapters}


async def test_maps_every_ticked_file_and_adds_missing_chapters(db_session, tmp_path):
    series, folder = await _setup(db_session, tmp_path, Chapter(number=1.0))
    one = _cbz(folder / "Test Series Ch. 0001.cbz")
    ten = _cbz(folder / "Test Series Ch. 0010.cbz")
    out = await map_file_numbers(series.id, FileMapNumbersIn(items=[
        FileMapNumberIn(file_path=str(one), number=1),
        FileMapNumberIn(file_path=str(ten), number=10),
    ]), db_session)
    assert out.mapped == 2 and out.skipped == []
    chapters = await _chapters(db_session, series.id)
    assert chapters[1.0].downloaded and chapters[1.0].file_path == str(one)
    assert chapters[10.0].downloaded and chapters[10.0].file_path == str(ten)


async def test_bad_rows_are_skipped_and_the_rest_still_map(db_session, tmp_path):
    series, folder = await _setup(
        db_session, tmp_path, Chapter(number=1.0), Chapter(number=2.0, excluded=True))
    one = _cbz(folder / "a.cbz")
    two = _cbz(folder / "b.cbz")
    dup = _cbz(folder / "c.cbz")
    out = await map_file_numbers(series.id, FileMapNumbersIn(items=[
        FileMapNumberIn(file_path=str(one), number=1),
        FileMapNumberIn(file_path=str(two), number=2),          # excluded
        FileMapNumberIn(file_path=str(dup), number=1),          # same number twice
        FileMapNumberIn(file_path=str(folder / "gone.cbz"), number=3),  # not on disk
        FileMapNumberIn(file_path=str(dup), number=-1),         # bad number
    ]), db_session)
    assert out.mapped == 1
    assert [s.file_path for s in out.skipped] == [
        str(two), str(dup), str(folder / "gone.cbz"), str(dup)]
    chapters = await _chapters(db_session, series.id)
    assert chapters[1.0].file_path == str(one)
    assert not chapters[2.0].downloaded
    assert 3.0 not in chapters


async def test_nothing_mapped_changes_nothing(db_session, tmp_path):
    series, folder = await _setup(db_session, tmp_path, Chapter(number=1.0))
    out = await map_file_numbers(series.id, FileMapNumbersIn(items=[]), db_session)
    assert out.mapped == 0 and out.skipped == []
