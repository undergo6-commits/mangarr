"""Fork: which sources may add chapters, and the cleanup of extras."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.chapter_authority import (
    allowed_numbers, creation_filter, effective_mode, is_split_part, numbering_source,
)
from mangarr.jobs import chapter_cleanup
from mangarr.models import Base, Chapter, Download, DownloadKind, DownloadStatus, HistoryEvent, Series


def ch(*numbers):
    return [SimpleNamespace(number=n) for n in numbers]


# a full source, a source that splits chapters into parts, a free-episodes-only source
FULL = ch(1, 2, 3, 4, 5, 5.5, 6)
SPLIT = ch(1, 4.1, 4.2, 5.1, 5.2, 6.1, 7.1)
FREE = ch(1, 2, 7)


def test_split_parts_are_decimals_without_their_whole_chapter():
    assert is_split_part(4.1, {4.1, 4.2})
    assert not is_split_part(5.5, {5, 5.5})
    assert not is_split_part(4.0, {4.0})


def test_numbering_source_is_the_one_with_most_whole_chapters():
    numbers = {name: {float(c.number) for c in lst} for name, lst in
               {"free": FREE, "split": SPLIT, "full": FULL}.items()}
    # "free" is first in priority but lists only three whole chapters
    assert numbering_source(numbers, ["free", "split", "full"]) == "full"
    # blocked / unordered sources never count
    assert numbering_source(numbers, ["free", "split"]) == "free"


def test_main_mode_only_lets_mangaupdates_and_the_numbering_source_add():
    allowed = creation_filter("main", {"free": FREE, "split": SPLIT, "full": FULL},
                              ["free", "split", "full"], {7.0})
    assert allowed("full", 5.5)          # a real special from the numbering source
    assert allowed("free", 7.0)          # MangaUpdates lists 7
    assert not allowed("split", 4.1)     # split part from another source
    assert not allowed("free", 2.0)      # not the numbering source (it can still fill 2)
    assert creation_filter("all", {}, [], None) is None

    top, numbers = allowed_numbers({"split": SPLIT, "full": FULL}, ["split", "full"], {7.0})
    assert top == "full" and numbers == {1, 2, 3, 4, 5, 5.5, 6, 7}


def test_mode_falls_back_to_the_global_setting():
    assert effective_mode(SimpleNamespace(chapter_list_mode=""), {"chapter_list_mode": "main"}) == "main"
    assert effective_mode(SimpleNamespace(chapter_list_mode="all"), {"chapter_list_mode": "main"}) == "all"
    assert effective_mode(SimpleNamespace(chapter_list_mode=""), {}) == "all"


@pytest.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_remove_rows_keeps_files_and_running_downloads(maker):
    async with maker() as session:
        series = Series(title="S", sort_title="s")
        extra = Chapter(number=4.1)
        on_disk = Chapter(number=4.2, downloaded=True, file_path="/x/4.2.cbz")
        running = Chapter(number=5.1)
        series.chapters.extend([extra, on_disk, running])
        session.add(series)
        await session.flush()
        session.add_all([
            Download(series_id=series.id, chapter_id=extra.id, kind=DownloadKind.DIRECT,
                     status=DownloadStatus.QUEUED, source_name="split", payload="a"),
            Download(series_id=series.id, chapter_id=running.id, kind=DownloadKind.DIRECT,
                     status=DownloadStatus.DOWNLOADING, source_name="split", payload="b"),
            HistoryEvent(series_id=series.id, chapter_id=extra.id, event="grabbed", source_name="split"),
        ])
        await session.commit()

        removed = await chapter_cleanup._remove_rows(session, series.id, [extra.id, on_disk.id, running.id])
        await session.commit()

        assert removed == 1
        numbers = sorted((await session.scalars(select(Chapter.number))).all())
        assert numbers == [4.2, 5.1]
        assert (await session.scalars(select(Download.status))).all() == [DownloadStatus.DOWNLOADING]
        assert (await session.scalars(select(HistoryEvent.chapter_id))).all() == [None]


def test_comicinfo_reads_are_cached_until_the_file_changes(tmp_path, monkeypatch):
    import os
    from zipfile import ZipFile

    from mangarr import comicinfo

    path = tmp_path / "Series - Ch. 0001.cbz"

    def write(number: str) -> None:
        with ZipFile(path, "w") as archive:
            archive.writestr("ComicInfo.xml", f"<ComicInfo><Number>{number}</Number></ComicInfo>")
            archive.writestr("001.jpg", b"page")

    write("1")
    reads = []
    real = comicinfo._read_comicinfo_uncached
    monkeypatch.setattr(comicinfo, "_read_comicinfo_uncached", lambda p: reads.append(p) or real(p))

    assert comicinfo.read_comicinfo(path).number == "1"
    assert comicinfo.read_comicinfo(path).number == "1"
    assert len(reads) == 1

    write("12")  # different size and mtime: a new archive version
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert comicinfo.read_comicinfo(path).number == "12"
    assert len(reads) == 2


def test_ownership_paths_are_limited_to_what_can_share_an_archive(tmp_path):
    from mangarr.metadata_issues import filter_paths_for
    from mangarr.models import RootFolder

    root = tmp_path / "lib"
    folder = root / "Series A"
    folder.mkdir(parents=True)
    other = root / "Series B"
    other.mkdir()
    mine = folder / "Series A - Ch. 0001.cbz"
    mine.write_bytes(b"x")
    alias_dir = tmp_path / "elsewhere"
    alias_dir.mkdir()
    alias = alias_dir / "renamed.cbz"
    alias.symlink_to(other / "Series B - Ch. 0001.cbz")
    series = Series(title="Series A", folder_name="Series A", root_folder=RootFolder(path=str(root)),
                    chapters=[Chapter(id=1, number=1, file_path=str(mine)),
                              Chapter(id=2, number=2, file_path=str(alias))])
    paths = [
        (1, str(mine)),                                    # its own file
        (2, str(alias)),                                   # its symlinked file
        (3, str(other / "Series B - Ch. 0001.cbz")),       # the symlink's target: shared
        (4, str(other / "Series B - Ch. 0002.cbz")),       # unrelated
        (5, str(tmp_path / "x" / "Series A - Ch. 0001.cbz")),  # same name elsewhere: an alias
    ]
    assert [cid for cid, _ in filter_paths_for(series, paths)] == [1, 2, 3, 5]
