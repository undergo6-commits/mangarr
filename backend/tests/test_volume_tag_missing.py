"""Fork: Issues offers to add a missing ComicInfo Volume, but only for
volumes from an official source (VIZ, Wikipedia) or set by hand."""

from zipfile import ZipFile

import pytest

from mangarr.comicinfo import read_comicinfo, update_comicinfo
from mangarr.metadata_issues import ArchiveOwnership, find_candidates
from mangarr.models import Chapter, RootFolder, Series


def make(tmp_path, xml, *, volume=3, source="viz", name="Tracked Ch. 0012.cbz", number=12):
    folder = tmp_path / "Tracked"
    folder.mkdir()
    path = folder / name
    with ZipFile(path, "w") as archive:
        archive.writestr("001.png", b"page")
        if xml is not None:
            archive.writestr("ComicInfo.xml", xml)
    chapter = Chapter(id=1, number=number, volume=volume, volume_source=source,
                      downloaded=True, file_path=str(path))
    series = Series(id=1, title="Tracked", folder_name="Tracked",
                    root_folder=RootFolder(path=str(tmp_path)), chapters=[chapter], extra_folders=[])
    return series, chapter, path


def findings(series, chapter):
    return find_candidates(series, ArchiveOwnership([(chapter.id, chapter.file_path)]))


@pytest.mark.parametrize("source", ["viz", "wikipedia", "manual"])
def test_verified_volume_missing_from_comicinfo_is_offered(tmp_path, source):
    series, chapter, _ = make(tmp_path, "<ComicInfo><Number>12</Number></ComicInfo>", source=source)
    [finding] = findings(series, chapter)
    assert finding.kind == "comicinfo_volume_missing"
    assert finding.field == "volume"
    assert finding.current_value is None and finding.suggested_value == "3"
    assert source in finding.title


@pytest.mark.parametrize("source", ["mangadex", "disk-inferred", "legacy", "", "comicinfo"])
def test_unverified_volumes_are_never_written(tmp_path, source):
    series, chapter, _ = make(tmp_path, "<ComicInfo><Number>12</Number></ComicInfo>", source=source)
    assert findings(series, chapter) == []


def test_unassigned_chapter_gets_nothing(tmp_path):
    series, chapter, _ = make(tmp_path, "<ComicInfo><Number>12</Number></ComicInfo>", volume=None)
    assert findings(series, chapter) == []


def test_file_without_a_chapter_number_is_left_alone(tmp_path):
    # a Volume tag alone would make Kavita read this file as a whole volume
    series, chapter, _ = make(tmp_path, "<ComicInfo><Title>x</Title></ComicInfo>", name="Tracked.cbz")
    assert findings(series, chapter) == []


def test_applying_the_fix_clears_the_issue(tmp_path):
    series, chapter, path = make(tmp_path, "<ComicInfo><Number>12</Number></ComicInfo>")
    [finding] = findings(series, chapter)
    update_comicinfo(path, {"volume": finding.suggested_value})
    info = read_comicinfo(path)
    assert info.volume == "3" and info.number == "12"
    assert findings(series, chapter) == []


# ---- roadmap V-06: "These volumes are correct" ----------------------------

from tests.test_metadata_issues import archive, repair_db  # noqa: E402,F401


async def test_confirming_volumes_marks_them_verified_and_offers_the_tags(repair_db):  # noqa: F811
    from mangarr.api import issues as issues_api, library as library_api

    session, _, series, path = repair_db
    second = path.with_name("Tracked Ch. 2.cbz")
    archive(second, "<ComicInfo><Number>2</Number></ComicInfo>")
    series.chapters.append(Chapter(
        number=2, volume=1, volume_source="mangadex", downloaded=True, file_path=str(second),
    ))
    series.chapters.append(Chapter(number=3, volume=None, volume_source=""))
    await session.commit()
    await issues_api.scan_issues(session)
    kinds = {i.kind for i in await issues_api.list_issues(ignored=False, series_id=series.id, session=session)}
    assert "comicinfo_volume_missing" not in kinds  # MangaDex volumes are never written

    out = await library_api.confirm_volumes(series.id, session)
    assert out.confirmed == 2  # chapters 1 and 2; chapter 3 has no volume
    by_number = {ch.number: ch for ch in series.chapters}
    assert by_number[2].volume_source == "manual" and by_number[2].volume_locked
    assert by_number[3].volume is None and by_number[3].volume_source == ""
    issues = await issues_api.list_issues(ignored=False, series_id=series.id, session=session)
    missing = [i for i in issues if i.kind == "comicinfo_volume_missing"]
    assert [(i.file_path, i.suggested_value) for i in missing] == [(str(second), "1")]

    assert (await library_api.confirm_volumes(series.id, session)).confirmed == 0
