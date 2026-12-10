"""Fork: performance PR 2 — less wasted Catalog work, same results."""

from __future__ import annotations

import threading

from mangarr import catalog_bridge
from mangarr.catalog.store import CatalogStore
from mangarr.models import Chapter
from tests.test_catalog_bridge import get_store, maker  # noqa: F401 (fixture)
from tests.test_catalog_downloads import accept, control, load, make_series, sources  # noqa: F401


async def _series(maker, tmp_path, title):  # noqa: F811
    folder = tmp_path / title  # make_series adds a root folder per call
    folder.mkdir()
    return await make_series(maker, folder, title)


def _counting(store: CatalogStore) -> list[int]:
    opened = [0]
    original = store._connect

    def connect():
        opened[0] += 1
        return original()

    store._connect = connect
    return opened


def test_nested_reads_share_one_connection(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    opened = _counting(store)
    with store.read() as outer:
        with store.read() as inner:
            assert inner is outer
            inner.execute("SELECT 1").fetchone()
    assert opened[0] == 1
    with store.read() as again:  # the outer read closed: a new connection
        assert again is not outer
    assert opened[0] == 2


def test_reads_on_other_threads_get_their_own_connection(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    seen = {}
    with store.read() as outer:
        def other():
            with store.read() as conn:
                seen["conn"] = conn
        t = threading.Thread(target=other)
        t.start()
        t.join()
    assert seen["conn"] is not outer


def test_a_write_inside_a_shared_read_is_seen_by_the_next_statement(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    with store.read() as conn:
        before = conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
        with store.write() as w:
            w.execute("INSERT INTO meta (key, value) VALUES ('perf-test', 'x')")
        assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == before + 1


async def test_one_series_row_matches_the_full_overview(maker, tmp_path, sources):  # noqa: F811
    first = await _series(maker, tmp_path, "First")
    second = await _series(maker, tmp_path, "Second")
    for sid in (first, second):
        async with maker() as session:
            series = await load(session, sid)
            series.mangaupdates_id = 70 + sid
            series.chapters.append(Chapter(number=1.1, monitored=True))  # old numbering
            await session.commit()
        collected = await catalog_bridge.collect_series(sid)
        accept(collected["series_uuid"], {"agree", "offset"})
    await control(maker, first)  # managed: its 1.1 is a leftover

    whole = await catalog_bridge._library()
    for sid in (first, second):
        assert await catalog_bridge._library(sid) == [s for s in whole if s["id"] == sid]
    assert await catalog_bridge._library(999) == []

    await catalog_bridge.refresh_overview()
    full = {r["id"]: r for r in catalog_bridge.overview()["series"]}
    assert full[first]["leftovers"] == ["1.1"] and full[second]["leftovers"] == []
    for sid in (first, second):
        assert await catalog_bridge.refresh_row(sid) == full[sid]
    assert await catalog_bridge.refresh_row(999) is None


async def test_full_overview_opens_catalog_db_once(maker, tmp_path, sources):  # noqa: F811
    for title in ("A", "B", "C"):
        sid = await _series(maker, tmp_path, title)
        await catalog_bridge.collect_series(sid)
    opened = _counting(get_store())
    rows = catalog_bridge._readiness_rows(await catalog_bridge._library())
    assert len(rows) == 3 and opened[0] <= 2  # leftovers pass + readiness pass


# ------------------------------------------------ PR 3: bulk actions, resets

async def test_bulk_action_recounts_only_its_series(maker, tmp_path, sources, monkeypatch):  # noqa: F811
    import asyncio

    first = await _series(maker, tmp_path, "First")
    second = await _series(maker, tmp_path, "Second")
    for sid in (first, second):
        await catalog_bridge.collect_series(sid)
    await catalog_bridge.refresh_overview()
    before = catalog_bridge.overview()
    recounted: list[list[int]] = []
    original = catalog_bridge._readiness_rows

    def counting(library):
        recounted.append(sorted(s["id"] for s in library))
        return original(library)

    monkeypatch.setattr(catalog_bridge, "_readiness_rows", counting)
    catalog_bridge.start_job("leftovers", [first])
    for _ in range(500):
        if not catalog_bridge.job_progress()["running"]:
            break
        await asyncio.sleep(0.02)
    after = catalog_bridge.overview()
    assert recounted == [[first]]  # not the whole library
    assert after["revision"] > before["revision"] and after["computed_at"] == before["computed_at"]
    assert sorted(r["id"] for r in after["series"]) == sorted(r["id"] for r in before["series"])


async def test_a_series_no_longer_linked_loses_its_row(maker, tmp_path, sources):  # noqa: F811
    from mangarr.models import Series

    sid = await _series(maker, tmp_path, "Gone")
    await catalog_bridge.collect_series(sid)
    await catalog_bridge.refresh_overview()
    assert any(r["id"] == sid for r in catalog_bridge.overview()["series"])
    async with maker() as session:
        (await session.get(Series, sid)).deletion_pending = True
        await session.commit()
    assert await catalog_bridge.refresh_rows({sid}) == {}
    assert not any(r["id"] == sid for r in catalog_bridge.overview()["series"])


def test_season_marker_search_is_unchanged():

    from mangarr.catalog.resets import _SEASON, season_of

    def old(*texts):
        for text in texts:
            m = _SEASON.search(text or "")
            if m:
                return int(m.group(1))
        return None

    cases = [("Mr. S", "12", None), (None, "Season 2 Chapter 1", "S3"), ("Chapter 4", "x", "S03"),
             ("", "", None), ("Ep. 5", None, "s 7"), ("Bonus S", None, "4"), ("Chapter 10", "Season", "2")]
    for case in cases:
        assert season_of(*case) == old(*case), case
# ---------------------------------------- PR 4: duplicate-page check lookups

def _cbz(path, pages):
    import zipfile

    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        for i, page in enumerate(pages):
            zf.writestr(f"{i:03d}.jpg", page)
    return str(path)


def test_duplicate_check_makes_one_stat_per_file(tmp_path, monkeypatch):
    import os

    from mangarr.download import direct
    from mangarr.library.matcher import page_bytes_signature

    files = [(float(n), _cbz(tmp_path / f"c{n}.cbz", [f"p{n}".encode()])) for n in range(1, 6)]
    calls = {"stat": 0, "lstat": 0}
    real_stat, real_lstat = os.stat, os.lstat

    def stat(*a, **k):
        calls["stat"] += 1
        return real_stat(*a, **k)

    def lstat(*a, **k):
        calls["lstat"] += 1
        return real_lstat(*a, **k)

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "lstat", lstat)
    assert direct._find_duplicate_pages(files, tmp_path / "new.cbz", ((1, 1),)) is None
    calls.update(stat=0, lstat=0)  # warm: what each later download costs
    assert direct._find_duplicate_pages(files, tmp_path / "new.cbz", ((1, 1),)) is None
    assert calls == {"stat": 6, "lstat": 0}  # the destination + one per file (was 4 lstat + 1 stat each)
    match = direct._find_duplicate_pages(files, tmp_path / "new.cbz", page_bytes_signature([b"p3"]))
    assert match == (3.0, files[2][1])


def test_duplicate_check_skips_the_destination_and_links_to_it(tmp_path):
    import os

    from mangarr.download import direct
    from mangarr.library.matcher import page_bytes_signature

    dest = tmp_path / "dest.cbz"
    _cbz(dest, [b"same"])
    link = tmp_path / "alias.cbz"
    os.link(dest, link)
    other = _cbz(tmp_path / "other.cbz", [b"same"])
    candidate = page_bytes_signature([b"same"])
    # the destination itself (any spelling) and a hard link to it are not duplicates
    existing = [(1.0, str(dest)), (2.0, str(tmp_path / "x" / ".." / "dest.cbz")), (3.0, str(link))]
    assert direct._find_duplicate_pages(existing, dest, candidate) is None
    assert direct._find_duplicate_pages([*existing, (4.0, other)], dest, candidate) == (4.0, other)
    # a missing file is simply not compared
    assert direct._find_duplicate_pages([(5.0, str(tmp_path / "gone.cbz"))], dest, candidate) is None
