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
