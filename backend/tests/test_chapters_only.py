"""Fork: the "chapters only" switch. Volumes are ignored everywhere — not in
file names, not in new ComicInfo, not from sources — and existing archives
that carry a Volume tag are offered for cleanup through Issues."""

from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from mangarr.chapter_metadata import apply_metadata_rows
from mangarr.library.naming import chapter_filename, templates_for
from mangarr.metadata_issues import ArchiveOwnership, find_candidates
from mangarr.models import Chapter, RootFolder, Series
from mangarr.settings_service import DEFAULTS, chapters_only, validate
from mangarr.sources.base import ChapterMetadata

WITH_VOLUME = "{series} - Vol. {volume:02d} Ch. {chapter:04.1f}"
NO_VOLUME = "{series} - Ch. {chapter:04.1f}"


def values(**overrides):
    return {**DEFAULTS, **overrides}


# ---- the setting ----------------------------------------------------------

def test_off_by_default():
    assert DEFAULTS["chapters_only"] == "false"
    assert chapters_only(DEFAULTS) is False


def test_setting_reads_true_only_for_true():
    assert chapters_only({"chapters_only": "true"}) is True
    assert chapters_only({"chapters_only": "false"}) is False
    assert chapters_only({}) is False


def test_setting_must_be_true_or_false():
    validate({"chapters_only": "true"})
    with pytest.raises(ValueError, match="chapters_only"):
        validate({"chapters_only": "yes"})


# ---- naming ---------------------------------------------------------------

def root_series(**root):
    return SimpleNamespace(root_folder=SimpleNamespace(**root))


def test_templates_keep_the_volume_template_when_volumes_are_on():
    series = root_series(naming_template=WITH_VOLUME, naming_template_no_volume="")
    assert templates_for(series, values()) == (WITH_VOLUME, DEFAULTS["naming_template_no_volume"])


def test_chapters_only_never_puts_a_volume_in_a_name():
    series = root_series(naming_template=WITH_VOLUME, naming_template_no_volume="")
    with_volume, no_volume = templates_for(series, values(chapters_only="true"))
    assert with_volume == no_volume == DEFAULTS["naming_template_no_volume"]
    # even for a chapter that still has a volume stored
    assert chapter_filename(with_volume, no_volume, "Tracked", 21, 3) == "Tracked - Ch. 0021.cbz"


def test_chapters_only_uses_the_root_folders_own_chapter_template():
    series = root_series(naming_template=WITH_VOLUME, naming_template_no_volume="{series} Chapter {chapter:03.1f}")
    with_volume, no_volume = templates_for(series, values(chapters_only="true"))
    assert with_volume == no_volume == "{series} Chapter {chapter:03.1f}"


# ---- source metadata ------------------------------------------------------

def test_metadata_merge_can_skip_volumes():
    chapters = [Chapter(number=1), Chapter(number=2)]
    rows = [ChapterMetadata(number=1, title="First", volume=1, source_name="viz"),
            ChapterMetadata(number=2, title="Second", volume=1, source_name="viz")]
    apply_metadata_rows(chapters, rows, "Example", volumes=False)
    assert [c.volume for c in chapters] == [None, None]
    assert [c.title for c in chapters] == ["First", "Second"]


def test_metadata_merge_still_applies_volumes_by_default():
    chapters = [Chapter(number=1)]
    apply_metadata_rows(chapters, [ChapterMetadata(number=1, title="First", volume=1, source_name="viz")], "Example")
    assert chapters[0].volume == 1


# ---- cleanup of existing archives -----------------------------------------

def make(tmp_path, xml, *, volume=3, source="mangadex", name="Tracked Ch. 0012.cbz", number=12):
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


def findings(series, chapter, *, only=True):
    return find_candidates(series, ArchiveOwnership([(chapter.id, chapter.file_path)]), chapters_only=only)


TAGGED = "<ComicInfo><Number>12</Number><Volume>3</Volume></ComicInfo>"
UNTAGGED = "<ComicInfo><Number>12</Number></ComicInfo>"


def test_a_volume_tag_is_offered_for_removal(tmp_path):
    series, chapter, path = make(tmp_path, TAGGED)
    [finding] = findings(series, chapter)
    assert finding.kind == "comicinfo_volume_unwanted"
    assert finding.field == "volume"
    assert finding.current_value == "3" and finding.suggested_value is None
    assert finding.file_path == str(path)


@pytest.mark.parametrize("volume,source", [(None, ""), (3, "viz"), (3, "manual"), (5, "disk-inferred")])
def test_removal_is_offered_whatever_the_volume_source_or_assignment(tmp_path, volume, source):
    # the tag is unwanted even when Mangarr has no volume, or trusts the tag
    series, chapter, _ = make(tmp_path, TAGGED, volume=volume, source=source)
    [finding] = findings(series, chapter)
    assert finding.kind == "comicinfo_volume_unwanted"


def test_an_untagged_archive_is_clean_and_no_volume_is_recommended(tmp_path):
    # with volumes on, an official volume would be added; with them off, never
    series, chapter, _ = make(tmp_path, UNTAGGED, volume=3, source="viz")
    assert findings(series, chapter) == []
    assert [f.kind for f in findings(series, chapter, only=False)] == ["comicinfo_volume_missing"]


def test_volumes_on_still_behaves_as_before(tmp_path):
    series, chapter, _ = make(tmp_path, TAGGED, volume=3, source="viz")
    assert findings(series, chapter, only=False) == []


def test_a_whole_volume_archive_keeps_its_volume_tag(tmp_path):
    # no chapter number in the name or in ComicInfo: the Volume tag is what
    # identifies the file, so removing it would change what readers see
    series, chapter, _ = make(tmp_path, "<ComicInfo><Volume>3</Volume></ComicInfo>", name="Tracked - Vol. 03.cbz")
    assert findings(series, chapter) == []


def test_applying_the_fix_removes_only_the_tag(tmp_path):
    from mangarr.comicinfo import read_comicinfo, update_comicinfo

    series, chapter, path = make(tmp_path, TAGGED)
    [finding] = findings(series, chapter)
    update_comicinfo(path, {"volume": finding.suggested_value})
    info = read_comicinfo(path)
    assert info.volume is None and info.number == "12"
    assert findings(series, chapter) == []
