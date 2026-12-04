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
