"""Fork: catalog file check — checking a series' files against the catalog (app side)."""

from __future__ import annotations

import json

from mangarr import catalog_bridge
from mangarr.models import Download, DownloadKind, DownloadStatus, RootFolder
from tests.test_catalog_bridge import maker  # noqa: F401 (fixture)
from tests.test_catalog_downloads import (  # noqa: F401
    TITLES,
    accept,
    control,
    load,
    make_series,
    sources,
)


async def _managed(maker, tmp_path):  # noqa: F811
    series_id = await make_series(maker, tmp_path)
    collected = await catalog_bridge.collect_series(series_id)
    for _ in range(2):  # "all sites agree" first, then site b's different numbering
        accept(collected["series_uuid"], {"agree", "offset"})
    await control(maker, series_id)
    async with maker() as session:
        series = await load(session, series_id)
        root = await session.get(RootFolder, series.root_folder_id)
        root.origin_source = "b"  # the folder's files came from site b
        await session.commit()
    return series_id


def _put(series, number, name, source=""):
    ch = next(c for c in series.chapters if c.number == number)
    ch.downloaded = True
    ch.file_path = f"{series.root_folder.path}/S/{name}"
    ch.file_source = source
    return ch


async def test_files_are_checked_and_only_results_are_recorded(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        ch100 = _put(series, 100.0, "S - Ch. 0100.cbz", source="a")
        session.add(Download(series_id=series_id, chapter_id=ch100.id, kind=DownloadKind.DIRECT,
                             status=DownloadStatus.DONE, source_name="a", payload="a0"))
        _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz")   # site b's 101 is chapter 100
        _put(series, 102.0, "Chapter 102.cbz")               # site b's 102 is chapter 101
        await session.commit()

    counts = await catalog_bridge.check_series_files(series_id, read_titles=False)
    assert counts["verified"] == 1 and counts["disagree"] == 2

    async with maker() as session:
        series = await load(session, series_id)
        by = {c.number: c for c in series.chapters}
        assert catalog_bridge.file_verified(by[100.0])
        # evidence only: no link is confirmed while the architecture is reviewed
        assert {c.catalog_link for c in series.chapters} <= {"", "number", "created"}
        check = json.loads(by[101.0].file_check)
        assert (check["v"], check["labels"], check["how"]) == ("disagree", ["100"], "file name")
        assert catalog_bridge.file_flag(by[102.0])["labels"] == ["101"]
        # nothing else moved: still linked, still downloaded, same files
        assert by[101.0].downloaded and by[101.0].file_path.endswith(f"Ep. 101 - {TITLES[0]}.cbz")

    report = await catalog_bridge.file_report()
    assert (report["verified"], report["flagged"]) == (1, 2)
    assert [i["number"] for i in report["items"]] == [101.0, 102.0]


async def test_a_new_file_drops_the_old_check(maker, tmp_path, sources):  # noqa: F811
    series_id = await _managed(maker, tmp_path)
    async with maker() as session:
        series = await load(session, series_id)
        _put(series, 101.0, f"Ep. 101 - {TITLES[0]}.cbz")
        await session.commit()
    await catalog_bridge.check_series_files(series_id, read_titles=False)
    async with maker() as session:
        series = await load(session, series_id)
        ch = next(c for c in series.chapters if c.number == 101.0)
        ch.file_path = ch.file_path.replace("Ep. 101", "other")
        assert catalog_bridge.file_flag(ch) is None   # the check was about the old file
        catalog_bridge.note_installed(series, ch, checked=True)
        assert catalog_bridge.file_verified(ch) and ch.catalog_link != "verified"


async def test_extras_setting_is_read_for_plans(maker):  # noqa: F811
    from mangarr import settings_service

    catalog_bridge.forget_extras_setting()
    assert await catalog_bridge.extras_wanted() is False
    async with maker() as session:
        await settings_service.set_many(session, {"catalog_extras": "true"})
    assert await catalog_bridge.extras_wanted() is True
    catalog_bridge.forget_extras_setting()


def test_a_title_mangarr_wrote_from_the_row_is_not_evidence():
    from types import SimpleNamespace

    row = SimpleNamespace(title="The Duel", title_source="suwa-1")
    assert not catalog_bridge._independent_title("The Duel", row)        # written from the row
    assert catalog_bridge._independent_title("Aftermath", row)           # says something else
    row.title_source = "comicinfo"                                      # the row read it from the file
    assert catalog_bridge._independent_title("The Duel", row)
