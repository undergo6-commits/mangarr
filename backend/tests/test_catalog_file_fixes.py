"""Fork (catalog step 6.2): fixing files that don't match."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mangarr import catalog_bridge, file_fixes
from mangarr.library.matcher import SET_ASIDE_DIR
from mangarr.models import Download, DownloadKind, DownloadStatus, HistoryEvent
from tests.test_catalog_bridge import maker  # noqa: F401 (fixture)
from tests.test_catalog_downloads import TITLES, load, sources  # noqa: F401
from tests.test_catalog_files import _managed


def _put(series, number, name, source=""):
    ch = next(c for c in series.chapters if c.number == number)
    path = Path(series.root_folder.path) / "S" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"pages of {name}".encode())
    ch.downloaded = True
    ch.file_path = str(path)
    ch.file_source = source
    return ch


async def _rows(maker, series_id):  # noqa: F811
    async with maker() as session:
        series = await load(session, series_id)
        return {c.number: c for c in series.chapters}


async def test_files_one_number_off_are_relinked_and_renamed(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz", source="b")  # site b's 101 is chapter 100
        _put(series, 102.0, "Chapter 102.cbz")                          # site b's 102 is chapter 101
        await session.commit()
    await catalog_bridge.check_series_files(series_id, read_titles=False)

    preview = await file_fixes.preview_series(series_id)
    assert (preview["move"], preview["set_aside"], preview["skip"]) == (2, 0, 0)
    assert [(i["from_number"], i["to_number"]) for i in preview["items"]] == [(101.0, 100.0), (102.0, 101.0)]
    # a preview changes nothing
    assert (tmp_path / "library" / "S" / "Chapter 102.cbz").exists()

    result = await file_fixes.apply_series(series_id)
    assert (result["done"], result["errors"]) == (2, 0)

    folder = tmp_path / "library" / "S"
    assert sorted(p.name for p in folder.iterdir()) == ["S - Ch. 0100.cbz", "S - Ch. 0101.cbz"]
    assert (folder / "S - Ch. 0100.cbz").read_bytes() == f"pages of Ep. 101 - {TITLES[0]}.cbz".encode()
    by = await _rows(maker, series_id)
    assert by[100.0].file_path == str(folder / "S - Ch. 0100.cbz") and by[100.0].downloaded
    assert by[100.0].file_source == "b"                      # same file, same origin
    assert by[101.0].file_path == str(folder / "S - Ch. 0101.cbz")
    assert not by[102.0].downloaded and by[102.0].file_path == ""   # missing now: monitoring fetches it
    assert catalog_bridge.file_verified(by[100.0]) and catalog_bridge.file_flag(by[101.0]) is None

    # checking again keeps the fix (the renamed file has lost its old evidence)
    await catalog_bridge.check_series_files(series_id, read_titles=False, recheck=True)
    by = await _rows(maker, series_id)
    assert json.loads(by[101.0].file_check)["how"].startswith("fixed")
    # and a scan reads the new names as the same chapters
    from mangarr.library.scanner import scan_series

    async with maker() as session:
        series = await load(session, series_id)
        scan_series(series, list(series.chapters), [folder])
        now = {c.number: c.file_path for c in series.chapters if c.downloaded}
    assert now == {100.0: str(folder / "S - Ch. 0100.cbz"), 101.0: str(folder / "S - Ch. 0101.cbz")}

    async with maker() as session:
        events = [e.event for e in (await session.execute(
            HistoryEvent.__table__.select())).all()]
    assert "catalog_file_fix" in events
    assert file_fixes.recent()[0]["series_id"] == series_id


async def test_a_chapter_that_has_its_file_gets_the_extra_set_aside(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        ch100 = _put(series, 100.0, "S - Ch. 0100.cbz", source="a")
        session.add(Download(series_id=series_id, chapter_id=ch100.id, kind=DownloadKind.DIRECT,
                             status=DownloadStatus.DONE, source_name="a", payload="a0"))
        _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz")   # also chapter 100
        await session.commit()
    await catalog_bridge.check_series_files(series_id, read_titles=False)

    preview = await file_fixes.preview_series(series_id)
    assert [i["action"] for i in preview["items"]] == ["set_aside"]
    result = await file_fixes.apply_series(series_id)
    assert result["done"] == 1

    folder = tmp_path / "library" / "S"
    aside = folder / SET_ASIDE_DIR / f"Ep. 101 - {TITLES[0]}.cbz"
    assert aside.exists()                                     # kept, not deleted
    by = await _rows(maker, series_id)
    assert by[100.0].file_path.endswith("S - Ch. 0100.cbz")  # untouched
    assert not by[101.0].downloaded

    from mangarr.library.matcher import find_media_files
    assert all(SET_ASIDE_DIR not in m.path.parts for m in find_media_files(folder))


async def test_undo_puts_files_and_links_back(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz", source="b")
        _put(series, 102.0, "Chapter 102.cbz")
        await session.commit()
    await catalog_bridge.check_series_files(series_id, read_titles=False)
    before = {n: (c.file_path, c.downloaded) for n, c in (await _rows(maker, series_id)).items()}
    result = await file_fixes.apply_series(series_id)

    undone = await file_fixes.undo(result["id"])
    assert undone["problems"] == []
    after = {n: (c.file_path, c.downloaded) for n, c in (await _rows(maker, series_id)).items()}
    assert after == before
    folder = tmp_path / "library" / "S"
    assert sorted(p.name for p in folder.iterdir()) == ["Chapter 102.cbz", f"Ep. 101 - {TITLES[0]}.cbz"]
    by = await _rows(maker, series_id)
    assert catalog_bridge.file_flag(by[101.0])["labels"] == ["100"]   # flagged again
    assert by[101.0].file_source == "b"
    with pytest.raises(ValueError):
        await file_fixes.undo(result["id"])


async def test_unclear_evidence_is_left_alone(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        ch = _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz")
        ch.file_check = json.dumps({"v": "disagree", "labels": ["100", "101"], "how": "title",
                                    "path": ch.file_path, "at": ""})
        part = _put(series, 102.0, "Chapter 102.cbz")
        part.file_check = json.dumps({"v": "part", "labels": ["101"], "how": "title",
                                      "path": part.file_path, "at": ""})
        await session.commit()
    preview = await file_fixes.preview_series(series_id)
    assert [(i["action"], i["reason"]) for i in preview["items"]] == [
        ("skip", "the evidence names more than one chapter")]
    result = await file_fixes.apply_series(series_id)
    assert result["done"] == 0 and (tmp_path / "library" / "S" / "Chapter 102.cbz").exists()
