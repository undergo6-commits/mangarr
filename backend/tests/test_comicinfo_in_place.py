"""Fork: faster metadata fixes.

A. ComicInfo.xml is edited in place: only the new entry and ZIP directory are
   written at the end of the archive, with a journal so a failure or crash
   puts the original bytes back.
B. With Chapters only on, a fix rechecks only the archives it changed.
D. A bulk fix asks Kavita to rescan once the whole batch is written.
"""

import asyncio
import os
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import comicinfo, db as db_module, metadata_issues, settings_service
from mangarr.api import issues as issues_api
from mangarr.comicinfo import ArchiveChanged, ComicInfoError, read_comicinfo, update_comicinfo
from mangarr.jobs import tasks
from mangarr.models import Base, Chapter, LibraryIssue, RootFolder, Series
from mangarr.schemas import IssueBulkResolveIn, IssueResolveIn

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture(autouse=True)
def in_place(monkeypatch):
    monkeypatch.setattr(comicinfo, "PATCH_IN_PLACE", True)


def archive(path: Path, xml: str | None, pages: int = 3, page_bytes: int = 50_000):
    with zipfile.ZipFile(path, "w") as zf:
        for number in range(1, pages + 1):
            zf.writestr(f"{number:03}.png", PNG + os.urandom(page_bytes))
        if xml is not None:
            zf.writestr("ComicInfo.xml", xml, compress_type=zipfile.ZIP_DEFLATED)


TAGGED = "<ComicInfo><Series>Tracked</Series><Number>1</Number><Volume>9</Volume></ComicInfo>"


# ---------------------------------------------------------------- A: in place

def test_edit_keeps_the_file_and_writes_only_a_little(tmp_path):
    path = tmp_path / "Tracked Ch. 1.cbz"
    archive(path, TAGGED)
    before = path.stat()
    pages = {name: zipfile.ZipFile(path).read(name) for name in ("001.png", "002.png", "003.png")}

    update_comicinfo(path, {"volume": None})

    after = path.stat()
    assert after.st_ino == before.st_ino  # same file, not a copy
    assert 0 < after.st_size - before.st_size < 1_000
    info = read_comicinfo(path)
    assert (info.volume, info.number, info.series) == (None, "1", "Tracked")
    with zipfile.ZipFile(path) as zf:
        assert zf.testzip() is None
        assert sorted(zf.namelist()) == ["001.png", "002.png", "003.png", "ComicInfo.xml"]
        assert {name: zf.read(name) for name in pages} == pages


def test_owner_and_mode_are_untouched(tmp_path):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    os.chmod(path, 0o640)
    update_comicinfo(path, {"volume": None})
    assert path.stat().st_mode & 0o777 == 0o640


def test_missing_comicinfo_is_added(tmp_path):
    path = tmp_path / "chapter.cbz"
    archive(path, None)
    update_comicinfo(path, {"series": "Tracked"})
    assert read_comicinfo(path).series == "Tracked"


def test_repeated_edits_stay_readable_and_small(tmp_path):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    size = path.stat().st_size
    for value in ("1", "2", None, "3", None):
        update_comicinfo(path, {"volume": value}, expected_revision=read_comicinfo(path).revision)
    assert read_comicinfo(path).volume is None
    assert path.stat().st_size - size < 2_000
    with zipfile.ZipFile(path) as zf:
        assert zf.namelist().count("ComicInfo.xml") == 1


def test_stale_revision_changes_nothing(tmp_path):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    original = path.read_bytes()
    with pytest.raises(ArchiveChanged):
        update_comicinfo(path, {"volume": None}, expected_revision="stale")
    assert path.read_bytes() == original


def test_a_failed_write_puts_the_original_bytes_back(tmp_path, monkeypatch, _comicinfo_journal):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    original = path.read_bytes()
    real = zipfile.ZipFile.writestr

    def fail_after_writing(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise OSError("share went away")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", fail_after_writing)
    with pytest.raises(ComicInfoError):
        update_comicinfo(path, {"volume": None})
    assert path.read_bytes() == original
    assert not list(_comicinfo_journal.glob("*"))


def test_a_bad_read_back_puts_the_original_bytes_back(tmp_path, monkeypatch):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    original = path.read_bytes()
    real = comicinfo._read_root
    calls = []

    def refuse_second_read(archive, member):
        calls.append(member.filename)
        if len(calls) > 1:  # the read-back after writing
            raise ComicInfoError("unreadable")
        return real(archive, member)

    monkeypatch.setattr(comicinfo, "_read_root", refuse_second_read)
    with pytest.raises(ComicInfoError):
        update_comicinfo(path, {"volume": None})
    assert path.read_bytes() == original


def test_an_interrupted_edit_is_undone_at_startup(tmp_path, _comicinfo_journal):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    original = path.read_bytes()
    with zipfile.ZipFile(path) as zf:
        start = zf.start_dir
    comicinfo._write_journal(path, start, len(original), original[start:])
    with open(path, "r+b") as handle:  # a crash after half a directory
        handle.seek(start)
        handle.write(b"\0" * 40)
        handle.truncate()

    assert comicinfo.recover_journals() == 1
    assert path.read_bytes() == original
    assert not list(_comicinfo_journal.glob("*.journal"))


def test_a_finished_edit_is_kept_at_startup(tmp_path, _comicinfo_journal):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    original = path.read_bytes()
    with zipfile.ZipFile(path) as zf:
        start = zf.start_dir
    comicinfo._write_journal(path, start, len(original), original[start:])
    update_comicinfo(path, {"volume": None})  # completed; journal left behind

    assert comicinfo.recover_journals() == 0
    assert read_comicinfo(path).volume is None
    assert not list(_comicinfo_journal.glob("*.journal"))


def test_falls_back_to_a_full_copy_when_it_cannot_patch(tmp_path, monkeypatch):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    inode = path.stat().st_ino
    monkeypatch.setattr(comicinfo, "_PATCH_TAIL_MAX", 1)  # directory "too large"
    update_comicinfo(path, {"volume": None})
    assert read_comicinfo(path).volume is None
    assert path.stat().st_ino != inode  # replaced by the copy


def test_read_cache_does_not_serve_the_old_tags(tmp_path):
    path = tmp_path / "chapter.cbz"
    archive(path, TAGGED)
    assert read_comicinfo(path).volume == "9"
    update_comicinfo(path, {"volume": None})
    assert read_comicinfo(path).volume is None


# ------------------------------------------------- B and D: scoped and batched

@pytest.fixture
async def library(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fix.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "SessionLocal", maker)
    monkeypatch.setattr(tasks, "_SERIES_LOCKS", {})
    lock = asyncio.Lock()
    monkeypatch.setattr(issues_api, "manual_archive_lock", lock)
    monkeypatch.setattr(metadata_issues, "manual_archive_lock", lock)
    notified = []
    from mangarr import kavita_sync

    monkeypatch.setattr(kavita_sync, "notify", lambda values, sid, reason="": notified.append(sid))

    root = tmp_path / "library"
    made = []
    async with maker() as session:
        await settings_service.set_many(session, {"chapters_only": "true"})
        shared_root = RootFolder(path=str(root))
        for name in ("Alpha", "Beta"):
            folder = root / name
            folder.mkdir(parents=True)
            series = Series(title=name, folder_name=name, root_folder=shared_root)
            for number in (1, 2, 3):
                path = folder / f"{name} Ch. {number}.cbz"
                archive(path, f"<ComicInfo><Series>{name}</Series><Number>{number}</Number>"
                              f"<Volume>1</Volume></ComicInfo>", pages=1, page_bytes=10)
                series.chapters.append(Chapter(number=number, downloaded=True, file_path=str(path)))
            session.add(series)
            made.append(series)
        await session.commit()
        for series in made:
            await metadata_issues.detect_series_issues(session, series)
        await session.commit()
        yield session, made, notified
    await engine.dispose()


async def _issues(session):
    return list((await session.scalars(select(LibraryIssue))).all())


async def test_bulk_fix_rechecks_only_changed_archives_and_rescans_kavita_once(library, monkeypatch):
    session, (alpha, beta), notified = library
    issues = await _issues(session)
    assert {issue.kind for issue in issues} == {"comicinfo_volume_unwanted"} and len(issues) == 6

    whole_series = []
    real_detect = metadata_issues.detect_series_issues

    async def counting_detect(*args, **kwargs):
        whole_series.append(args[1].id)
        return await real_detect(*args, **kwargs)

    monkeypatch.setattr(issues_api, "detect_series_issues", counting_detect)
    monkeypatch.setattr(issues_api, "current_candidates", None)  # must not be needed

    chosen = [issue.public_id for issue in issues if issue.series_id == alpha.id][:2] + \
        [issue.public_id for issue in issues if issue.series_id == beta.id][:1]
    result = await issues_api.bulk_resolve_issues(IssueBulkResolveIn(ids=chosen), session)

    assert result == {"applied": 3, "skipped": 0, "errors": []}
    assert whole_series == []  # nothing read the rest of either series
    assert sorted(notified) == sorted([alpha.id, beta.id])  # once each, at the end
    left = await _issues(session)
    assert len(left) == 3 and not {issue.public_id for issue in left} & set(chosen)
    for issue in left:  # the untouched issues are unchanged and still fixable
        assert read_comicinfo(Path(issue.file_path)).volume == "1"


async def test_single_fix_rechecks_only_its_archive(library, monkeypatch):
    session, (alpha, _), _ = library
    issue = next(issue for issue in await _issues(session) if issue.series_id == alpha.id)
    monkeypatch.setattr(issues_api, "detect_series_issues", None)
    monkeypatch.setattr(issues_api, "current_candidates", None)
    monkeypatch.setattr(issues_api, "_notify_reader", lambda *args: asyncio.sleep(0))

    await issues_api.resolve_issue(issue.public_id, IssueResolveIn(revision=issue.revision), session)

    assert read_comicinfo(Path(issue.file_path)).volume is None
    assert len(await _issues(session)) == 5


async def test_without_chapters_only_the_whole_series_is_rechecked(library, monkeypatch):
    session, (alpha, _), _ = library
    await settings_service.set_many(session, {"chapters_only": "false"})
    await session.commit()
    assert await metadata_issues.file_candidates(session, alpha, {alpha.chapters[0].file_path}) is None


# ------------------------------------------- ownership: narrower and reused

def _series_with(paths):
    root = RootFolder(path=str(Path(paths[0]).parent.parent))
    series = Series(id=1, title="Tracked", folder_name=Path(paths[0]).parent.name, root_folder=root,
                    extra_folders=[])
    series.chapters = [Chapter(id=index + 1, number=index + 1, downloaded=True, file_path=str(path))
                       for index, path in enumerate(paths)]
    return series


def test_same_name_in_an_unrelated_folder_is_not_checked(tmp_path):
    mine, theirs = tmp_path / "Mine", tmp_path / "Theirs"
    mine.mkdir()
    theirs.mkdir()
    archive(mine / "Chapter 001.cbz", TAGGED, pages=1, page_bytes=10)
    archive(theirs / "Chapter 001.cbz", TAGGED, pages=1, page_bytes=10)
    series = _series_with([mine / "Chapter 001.cbz"])
    paths = [(1, str(mine / "Chapter 001.cbz")), (99, str(theirs / "Chapter 001.cbz"))]

    assert metadata_issues.filter_paths_for(series, paths) == [(1, str(mine / "Chapter 001.cbz"))]


def test_a_hardlinked_archive_still_checks_same_names_everywhere(tmp_path):
    mine, theirs = tmp_path / "Mine", tmp_path / "Theirs"
    mine.mkdir()
    theirs.mkdir()
    archive(mine / "Chapter 001.cbz", TAGGED, pages=1, page_bytes=10)
    os.link(mine / "Chapter 001.cbz", theirs / "Chapter 001.cbz")
    series = _series_with([mine / "Chapter 001.cbz"])
    paths = [(1, str(mine / "Chapter 001.cbz")), (99, str(theirs / "Chapter 001.cbz"))]

    kept = metadata_issues.filter_paths_for(series, paths)
    assert (99, str(theirs / "Chapter 001.cbz")) in kept
    owners = metadata_issues.ArchiveOwnership(kept).owners
    stat_ = (mine / "Chapter 001.cbz").stat()
    assert owners[(stat_.st_dev, stat_.st_ino)] == {1, 99}  # still seen as shared


def test_another_spelling_of_the_series_folder_is_still_checked(tmp_path):
    mine = tmp_path / "Mine"
    mine.mkdir()
    archive(mine / "Chapter 001.cbz", TAGGED, pages=1, page_bytes=10)
    alias = tmp_path / "Alias"
    alias.symlink_to(mine, target_is_directory=True)
    series = _series_with([mine / "Chapter 001.cbz"])
    paths = [(1, str(mine / "Chapter 001.cbz")), (99, str(alias / "Chapter 001.cbz"))]

    assert (99, str(alias / "Chapter 001.cbz")) in metadata_issues.filter_paths_for(series, paths)


async def test_a_batch_builds_the_ownership_index_once_per_series(library, monkeypatch):
    session, (alpha, beta), _ = library
    builds = []
    real = issues_api.load_series_archive_ownership

    async def counting(session, series):
        builds.append(series.id)
        return await real(session, series)

    monkeypatch.setattr(issues_api, "load_series_archive_ownership", counting)
    monkeypatch.setattr(metadata_issues, "load_series_archive_ownership", counting)
    ids = [issue.public_id for issue in await _issues(session)]
    result = await issues_api.bulk_resolve_issues(IssueBulkResolveIn(ids=ids), session)

    assert result["applied"] == 6
    assert sorted(builds) == sorted([alpha.id, beta.id])  # not once per archive


async def test_a_shared_archive_is_still_refused_with_the_reused_index(library, monkeypatch):
    session, (alpha, beta), _ = library
    # make one of Alpha's archives the same physical file as one of Beta's
    # (same file name in Beta's folder, which is how a hardlinked import looks)
    a_path = Path(alpha.chapters[0].file_path)
    b_path = Path(beta.chapters[0].file_path).with_name(a_path.name)
    Path(beta.chapters[0].file_path).unlink()
    os.link(a_path, b_path)
    beta.chapters[0].file_path = str(b_path)
    await session.commit()
    issue = next(item for item in await _issues(session) if item.file_path == str(a_path))

    result = await issues_api.bulk_resolve_issues(IssueBulkResolveIn(ids=[issue.public_id]), session)

    assert result["applied"] == 0 and result["skipped"] == 1
    assert read_comicinfo(a_path).volume == "1"
