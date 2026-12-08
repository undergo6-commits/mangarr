"""Fork: retired source cleanup — only junk files are targeted."""

import zipfile
from types import SimpleNamespace

from mangarr.jobs.source_purge import _judge, page_count

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
BALL = "suwa-1448906013733277368"


def archive(path, pages):
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(pages):
            zf.writestr(f"{i:03d}.png", PNG)
    return str(path)


def chapter(i, number, path, source=""):
    return SimpleNamespace(id=i, number=number, file_path=path, file_source=source,
                           downloaded=True, excluded=False)


def test_page_count_flags_empty_and_unreadable_files(tmp_path):
    empty = tmp_path / "empty.cbz"
    empty.write_bytes(b"")
    rar = tmp_path / "rar.cbz"
    rar.write_bytes(b"Rar!\x1a\x07\x00junk")
    assert page_count(str(empty)) == "0 bytes"
    assert page_count(str(rar)).startswith("not a readable archive")
    assert page_count(archive(tmp_path / "ok.cbz", 5)) == 5


def test_judge_keeps_other_releases_and_flags_only_junk(tmp_path):
    chapters = [chapter(i, float(i), archive(tmp_path / f"c{i}.cbz", 30)) for i in range(1, 6)]
    part = chapter(10, 3.1, archive(tmp_path / "p31.cbz", 32), BALL)           # another release: kept
    volume = chapter(11, 8.1, archive(tmp_path / "v8.cbz", 180), BALL)        # a whole volume
    empty_path = tmp_path / "e.cbz"
    empty_path.write_bytes(b"")
    empty = chapter(12, 9.1, str(empty_path), BALL)
    series = SimpleNamespace(id=1, title="S", chapters=[*chapters, part, volume, empty],
                             source_links=[SimpleNamespace(source_name=BALL)])

    finding = _judge(series, BALL)

    assert finding.linked
    assert [i["number"] for i in finding.broken] == [9.1]
    assert [i["number"] for i in finding.volumes] == [8.1]
    assert finding.kept == 1
    assert finding.typical_pages == 30


def test_volume_check_needs_enough_other_files(tmp_path):
    big = chapter(2, 8.1, archive(tmp_path / "v.cbz", 200), BALL)
    series = SimpleNamespace(id=1, title="S", chapters=[big], source_links=[])
    finding = _judge(series, BALL)
    assert finding is None  # not linked, nothing provably junk


def test_series_without_the_source_is_skipped(tmp_path):
    series = SimpleNamespace(id=1, title="S", chapters=[chapter(1, 1.0, archive(tmp_path / "a.cbz", 3))],
                             source_links=[])
    assert _judge(series, BALL) is None
