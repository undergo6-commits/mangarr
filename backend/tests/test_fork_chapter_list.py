"""Fork: whole chapters added on real evidence (chapter_list), the source
chapter preview summary, and the main-mode cleanup keeping such chapters."""

import zipfile

from mangarr.api.library import describe_source_chapters
from mangarr.chapter_list import active_span, disk_whole_number, fills_whole_gap
from mangarr.jobs.chapter_cleanup import _whole_with_evidence
from mangarr.library.matcher import _media_of
from mangarr.library.scanner import preview_whole_chapters, scan_series
from mangarr.models import Chapter, Series

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
TITLE = "A White Mage Who Was Exiled"


def make_cbz(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("001.png", PNG)


def split_series(numbers):
    series = Series(id=1, title=TITLE, folder_name="White Mage", alt_titles="", monitored=True)
    series.chapters.extend(
        Chapter(id=i + 1, series_id=1, number=float(n), downloaded=False, file_path="")
        for i, n in enumerate(numbers)
    )
    return series


def test_fills_whole_gap_only_for_a_whole_chapter_with_decimals():
    assert fills_whole_gap(10, {9, 10.1, 10.2})
    assert not fills_whole_gap(10, {9, 10, 10.1})      # already tracked
    assert not fills_whole_gap(10.5, {10.1})           # not whole
    assert not fills_whole_gap(11, {10.1, 10.2})       # no decimals of 11
    assert not fills_whole_gap(0, {0.5})               # chapter 0 is never implied


def test_disk_whole_number_needs_an_explicit_single_chapter_inside_the_span(tmp_path):
    span = active_span([1, 2.1, 34.1])
    known = {1.0, 2.1, 34.1}

    def number(name):
        return disk_whole_number(_media_of(tmp_path / name, is_dir=False), known, span)

    assert number(f"{TITLE} - Ch. 0003.cbz") == 3.0
    assert number(f"{TITLE} Vol. 01 Ch. 0004.cbz") == 4.0     # a volume in the name is fine
    assert number(f"{TITLE} - Ch. 0099.cbz") is None          # outside the series' span
    assert number(f"{TITLE} - Ch. 0001.cbz") is None          # already tracked
    assert number(f"{TITLE} - Ch. 0010.5.cbz") is None        # decimals keep their own rule
    assert number(f"{TITLE} - Ch. 003-005.cbz") is None       # a range
    assert number(f"{TITLE} Vol. 02.cbz") is None             # a volume archive


def test_scan_adds_whole_chapters_named_on_disk_and_matches_them(tmp_path):
    series = split_series([1, 2.1, 2.2, 3.1, 3.2, 34.1])
    files = [tmp_path / f"{TITLE} - Ch. {n:04d}.cbz" for n in (3, 4)]
    for path in files:
        make_cbz(path)

    preview = preview_whole_chapters(series, list(series.chapters), [tmp_path])
    assert [number for number, _ in preview] == [3.0, 4.0]

    result = scan_series(series, list(series.chapters), [tmp_path])

    assert result.added_chapters == 2
    by_number = {c.number: c for c in series.chapters}
    assert by_number[3.0].downloaded and by_number[3.0].file_path == str(files[0])
    assert by_number[4.0].downloaded and by_number[4.0].file_path == str(files[1])
    # the decimals stay as they are
    assert {3.1, 3.2, 2.1, 2.2} <= set(by_number)
    assert not result.unmatched


def test_decimals_alone_never_create_their_whole_chapter(tmp_path):
    """Some series really start a chapter at 10.1 — no phantom chapter 10."""
    series = split_series([9, 10.1, 10.2, 11])
    make_cbz(tmp_path / f"{TITLE} - Ch. 0010.1.cbz")

    result = scan_series(series, list(series.chapters), [tmp_path])

    assert 10.0 not in {c.number for c in series.chapters}
    assert result.added_chapters == 0


def test_excluded_chapter_is_not_brought_back_from_disk(tmp_path):
    series = split_series([1, 2.1, 5])
    excluded = Chapter(id=99, series_id=1, number=3.0, excluded=True)
    series.chapters.append(excluded)
    make_cbz(tmp_path / f"{TITLE} - Ch. 0003.cbz")

    active = [c for c in series.chapters if not c.excluded]
    result = scan_series(series, active, [tmp_path])

    assert result.added_chapters == 0
    assert [c.number for c in series.chapters].count(3.0) == 1


def test_describe_source_chapters_flags_split_and_mismatched_lists():
    tracked = {float(n) for n in range(1, 21)}
    whole = describe_source_chapters([float(n) for n in range(1, 21)] + [10.5], tracked)
    assert whole["style"] == "whole" and whole["covered_whole"] == 20

    parts = [n + p for n in range(1, 21) for p in (0.1, 0.2)]
    split = describe_source_chapters(parts + [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0,
                                              11.0, 12.0], tracked)
    assert split["style"] == "split"

    offset = describe_source_chapters([float(n) for n in range(101, 141)], tracked)
    assert offset["style"] == "mismatch"
    assert offset["untracked_count"] == 40

    empty = describe_source_chapters([], tracked)
    assert empty["style"] == "empty"


def test_main_mode_cleanup_keeps_evidenced_whole_chapters():
    span = (1.0, 34.1)
    with_file = Chapter(id=1, number=3.0, downloaded=True, file_path="/x/Ch. 0003.cbz")
    assert _whole_with_evidence(with_file, {1.0, 3.0, 3.1}, set(), span)

    outside = Chapter(id=2, number=150.0, downloaded=True, file_path="/x/Ch. 0150.cbz")
    assert not _whole_with_evidence(outside, {1.0, 150.0}, set(), span)

    listed = Chapter(id=3, number=10.0, downloaded=False, file_path="")
    assert _whole_with_evidence(listed, {9.0, 10.0, 10.1}, {10.0}, span)
    assert not _whole_with_evidence(listed, {9.0, 10.0}, {10.0}, span)

    decimal = Chapter(id=4, number=10.1, downloaded=True, file_path="/x/Ch. 0010.1.cbz")
    assert not _whole_with_evidence(decimal, {10.1}, set(), span)


def test_series_without_a_source_gets_rows_from_whole_chapter_files(tmp_path):
    """Fork (Parallel Paradise): files sat unmatched until a source was linked."""
    series = split_series([])
    files = [tmp_path / name for name in ("Vol.01 Chapter 001.cbz", "Chapter 002.cbz", "Vol.03 Ch. 25.cbz")]
    for path in files:
        make_cbz(path)

    assert scan_series(series, list(series.chapters), [tmp_path]).added_chapters == 0  # as before
    result = scan_series(series, list(series.chapters), [tmp_path], no_sources=True)

    assert result.added_chapters == 3
    assert sorted(c.number for c in series.chapters if c.downloaded) == [1.0, 2.0, 25.0]
    assert not result.unmatched and result.volume_files == 0


def test_chapters_only_never_reads_a_chapter_file_as_a_volume(tmp_path):
    series = split_series([1, 2, 3])
    for c in series.chapters:
        c.volume = 1
    make_cbz(tmp_path / "Vol.01 Chapter 040.cbz")  # no row 40

    result = scan_series(series, list(series.chapters), [tmp_path], chapters_only=True)
    assert not any(c.downloaded for c in series.chapters)
    assert [m.path.name for m in result.unmatched] == ["Vol.01 Chapter 040.cbz"]

    # without chapters-only the old behaviour stands: it covers volume 1
    result = scan_series(series, list(series.chapters), [tmp_path])
    assert all(c.downloaded for c in series.chapters)
