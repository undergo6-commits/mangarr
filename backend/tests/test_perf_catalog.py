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

    def counting(library, **kwargs):
        recounted.append(sorted(s["id"] for s in library))
        return original(library, **kwargs)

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


# ------------------------------------- PR 5: saved overview, changed-only

def _changes(store):
    with store.read() as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT series_uuid, seq FROM catalog_changes")}


def test_every_kind_of_catalog_write_moves_its_series_counter(tmp_path):
    from mangarr.catalog import review, verify
    from mangarr.catalog.readiness import record_collection
    from mangarr.catalog.store import GLOBAL_CHANGES
    from tests.test_catalog_plan import accept_all, make

    store, uuid = make(tmp_path)
    other = _changes(store)
    assert other[uuid] > 0  # recording observations counted

    def moved(action, key=uuid):
        before = _changes(store).get(key, 0)
        action()
        return _changes(store).get(key, 0) > before

    assert moved(lambda: accept_all(store, uuid))  # decisions + mappings
    assert moved(lambda: record_collection(store, uuid, "complete", 3, 3))
    with store.read() as conn:
        release_id = conn.execute("SELECT r.id FROM catalog_releases r JOIN catalog_provider_series ps"
                                  " ON ps.id=r.provider_series_id WHERE ps.series_uuid=?", (uuid,)).fetchone()[0]

    def hand_edit():  # like a fix run by hand on the VM
        with store.write() as conn:
            conn.execute("UPDATE catalog_releases SET listed=0 WHERE id=?", (release_id,))

    assert moved(hand_edit)

    def unresolved():
        with store.write() as conn:
            conn.execute("INSERT OR REPLACE INTO catalog_unresolved (release_id, reason, updated_at)"
                         " VALUES (?, 'test', 'now')", (release_id,))

    assert moved(unresolved)
    assert moved(lambda: verify.set_auto(store, True), GLOBAL_CHANGES)
    assert moved(lambda: review.set_deferred(store, uuid, "agree", True))  # a "later" answer
    assert not moved(lambda: review.set_deferred(store, uuid, "agree", False), GLOBAL_CHANGES)


async def _overview_pass(full=False):
    await catalog_bridge.refresh_overview(full)
    return catalog_bridge._last_pass["calculated"], {r["id"]: r for r in catalog_bridge.overview()["series"]}


async def test_only_changed_series_are_recalculated(maker, tmp_path, sources):  # noqa: F811
    from tests.test_catalog_plan import accept_all

    first = await _series(maker, tmp_path, "First")
    second = await _series(maker, tmp_path, "Second")
    uuids = {}
    for sid in (first, second):
        uuids[sid] = (await catalog_bridge.collect_series(sid))["series_uuid"]
    n, rows = await _overview_pass()
    assert n == 2
    n, again = await _overview_pass()
    assert n == 0 and again == rows  # nothing changed: nothing recalculated, same rows

    accept_all(get_store(), uuids[first])  # an answer
    n, after = await _overview_pass()
    assert n == 1 and after[second] == rows[second]
    assert after[first] != rows[first]

    async with maker() as session:  # a download changes what you have
        series = await load(session, second)
        series.chapters.append(Chapter(number=1.0, downloaded=True, file_path="/x/1.cbz"))
        await session.commit()
    n, _ = await _overview_pass()
    assert n == 1

    n, full = await _overview_pass(full=True)
    assert n == 2
    n, changed_only = await _overview_pass()
    assert n == 0 and changed_only == full  # changed-only equals a full recount


async def test_a_restart_shows_the_saved_overview_then_recounts_only_changes(maker, tmp_path, sources):  # noqa: F811
    sid = await _series(maker, tmp_path, "Saved")
    await catalog_bridge.collect_series(sid)
    _, rows = await _overview_pass()
    assert (get_store().path.parent / catalog_bridge.OVERVIEW_FILE).exists()

    # as after a restart
    catalog_bridge._overview.update(series=[], computed_at=None, from_disk=False)
    catalog_bridge._saved.clear()
    catalog_bridge._loaded = False
    shown = catalog_bridge.overview()
    assert shown["from_disk"] and {r["id"]: r for r in shown["series"]} == rows
    n, again = await _overview_pass()
    assert n == 0 and again == rows and not catalog_bridge.overview()["from_disk"]


async def test_a_new_build_recalculates_everything(maker, tmp_path, sources, monkeypatch):  # noqa: F811
    sid = await _series(maker, tmp_path, "Build")
    await catalog_bridge.collect_series(sid)
    await _overview_pass()
    monkeypatch.setattr(catalog_bridge, "_algorithm", "another-build")
    n, _ = await _overview_pass()
    assert n == 1


# ------------------------------------------ PR 6: saved page signatures

def test_saved_signatures_survive_a_restart_without_reopening(tmp_path, monkeypatch):
    import os

    from mangarr.library import matcher
    from mangarr.library.matcher import archive_source_page_signature, page_bytes_signature

    path = tmp_path / "c1.cbz"
    _cbz(path, [b"one", b"two"])
    expected = page_bytes_signature([b"one", b"two"])
    assert archive_source_page_signature(path) == expected
    matcher._source_page_signature_cache._items.clear()  # as after a restart

    opened = []
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    assert archive_source_page_signature(path) == expected
    assert str(path) not in opened


def test_a_changed_file_is_read_again(tmp_path):
    import os

    from mangarr.library import matcher
    from mangarr.library.matcher import archive_source_page_signature, page_bytes_signature

    path = tmp_path / "c1.cbz"
    _cbz(path, [b"old"])
    assert archive_source_page_signature(path) == page_bytes_signature([b"old"])
    replacement = tmp_path / "new.cbz"
    _cbz(replacement, [b"new", b"pages"])
    os.replace(replacement, path)  # new inode, size and time
    matcher._source_page_signature_cache._items.clear()
    assert archive_source_page_signature(path) == page_bytes_signature([b"new", b"pages"])


def test_a_broken_saved_cache_never_stops_the_check(tmp_path, monkeypatch):
    from mangarr.library import matcher
    from mangarr.library.matcher import archive_source_page_signature, page_bytes_signature

    broken = matcher.SavedSignatures(tmp_path / "is-a-folder")
    (tmp_path / "is-a-folder").mkdir()
    monkeypatch.setattr(matcher._source_page_signature_cache, "_saved", broken)
    path = tmp_path / "c1.cbz"
    _cbz(path, [b"x"])
    assert archive_source_page_signature(path) == page_bytes_signature([b"x"])
    assert broken._off
    matcher._source_page_signature_cache._items.clear()
    assert archive_source_page_signature(path) == page_bytes_signature([b"x"])


# ------------------------------------------------------ PR 7: indexes

async def test_frequent_lookups_use_an_index(tmp_path):
    import sqlite3

    from sqlalchemy.ext.asyncio import create_async_engine

    from mangarr import db
    from mangarr.models import Base

    path = tmp_path / "m.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for name, table, columns, where in db._INDEXES:
            await conn.exec_driver_sql(f"CREATE INDEX {name} ON {table} ({columns})"
                                       + (f" WHERE {where}" if where else ""))
    await engine.dispose()
    conn = sqlite3.connect(path)
    cases = {
        "SELECT id FROM downloads WHERE kind = ? AND status = ?": "ix_downloads_kind_status",
        "SELECT id FROM downloads WHERE series_id = ? AND status IN (?, ?)": "ix_downloads_series_status",
        "SELECT id FROM history WHERE series_id = ? ORDER BY id DESC": "ix_history_series",
        "SELECT id FROM history WHERE chapter_id IN (?, ?)": "ix_history_chapter",
        "SELECT id FROM library_issues WHERE series_id = ?": "ix_library_issues_series",
        ("SELECT count(chapters.id) FROM chapters JOIN series ON series.id = chapters.series_id"
         " WHERE chapters.monitored = 1 AND chapters.downloaded = 0 AND chapters.excluded = 0"
         " AND series.monitored = 1"): "ix_chapters_wanted",
    }
    for sql, index in cases.items():
        plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, [1] * sql.count("?")))
        assert index in plan, (sql, plan)


# ------------------------------------- PR 8: resume a bulk action after restart

def _fake_job(monkeypatch, tmp_path, seen, *, stop_after=None):
    """Bulk action that records each series; optionally 'crashes' (cancels,
    like a shutdown) after a number of series."""
    import asyncio

    monkeypatch.setattr(catalog_bridge, "_job_path", lambda: tmp_path / "bulk-job.json")
    monkeypatch.setitem(catalog_bridge._job, "running", False)

    async def fake(sid, item):
        if stop_after is not None and len(seen) >= stop_after:
            raise asyncio.CancelledError
        seen.append(sid)
        return "" if sid % 2 else "even"

    async def nothing(*args, **kwargs):
        return None

    for name in ("_bulk_leftovers", "_bulk_fix_files"):
        monkeypatch.setattr(catalog_bridge, name, fake)
    monkeypatch.setattr(catalog_bridge, "refresh_rows", nothing)
    monkeypatch.setattr(catalog_bridge, "refresh_overview", nothing)


async def _wait_job():
    import asyncio

    for _ in range(500):
        if not catalog_bridge.job_progress()["running"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("bulk action did not finish")


async def test_a_finished_bulk_action_leaves_nothing_to_resume(tmp_path, monkeypatch):
    seen: list[int] = []
    _fake_job(monkeypatch, tmp_path, seen)
    catalog_bridge.start_job("leftovers", [1, 2, 3])
    await _wait_job()
    assert seen == [1, 2, 3]
    assert not (tmp_path / "bulk-job.json").exists()
    assert await catalog_bridge.resume_interrupted_job() is None


async def test_an_interrupted_bulk_action_resumes_at_the_next_series(tmp_path, monkeypatch):
    import asyncio
    import json

    seen: list[int] = []
    _fake_job(monkeypatch, tmp_path, seen, stop_after=2)
    catalog_bridge.start_job("leftovers", [1, 2, 3, 4, 5])
    for task in list(catalog_bridge._tasks):
        try:
            await task
        except asyncio.CancelledError:
            pass
    saved = json.loads((tmp_path / "bulk-job.json").read_text())
    assert saved["next"] == 2 and saved["ok"] == 1 and len(saved["skipped"]) == 1

    # "restart": fresh progress, then resume
    seen2: list[int] = []
    _fake_job(monkeypatch, tmp_path, seen2)
    catalog_bridge._job.update(done=0, total=0, ok=0, skipped=[], error="")
    progress = await catalog_bridge.resume_interrupted_job()
    assert progress["running"] and progress["done"] == 2 and progress["total"] == 5
    await _wait_job()
    assert seen2 == [3, 4, 5]  # finished series are not redone
    final = catalog_bridge.job_progress()
    assert final["done"] == 5 and final["ok"] == 3 and final["skipped_count"] == 2
    assert not (tmp_path / "bulk-job.json").exists()


async def test_fixing_files_is_never_restarted_on_its_own(tmp_path, monkeypatch):
    import json

    seen: list[int] = []
    _fake_job(monkeypatch, tmp_path, seen)
    (tmp_path / "bulk-job.json").write_text(json.dumps(
        {"kind": "fixfiles", "items": [{"series_id": 1}, {"series_id": 2}], "next": 1,
         "ok": 1, "skipped": []}))
    progress = await catalog_bridge.resume_interrupted_job()
    assert not progress["running"] and "Interrupted by a restart after 1 of 2" in progress["error"]
    assert seen == [] and not (tmp_path / "bulk-job.json").exists()


async def test_an_unreadable_saved_bulk_action_is_ignored(tmp_path, monkeypatch):
    _fake_job(monkeypatch, tmp_path, [])
    (tmp_path / "bulk-job.json").write_text("{not json")
    assert await catalog_bridge.resume_interrupted_job() is None
    assert not (tmp_path / "bulk-job.json").exists()


# ---------------------------------- saved chapter lists, pruning saved caches

def _viz(monkeypatch, calls):
    import httpx

    from mangarr.sources import viz
    from mangarr.sources.base import ChapterMetadata

    def answer(request):
        calls.append(str(request.url))
        return httpx.Response(200, text="<html></html>")

    monkeypatch.setattr(viz, "parse_archive", lambda text, url: [
        ChapterMetadata(source_name="viz", number=1.0, volume=1, title="One"),
        ChapterMetadata(source_name="viz", number=None, volume=1, title="Extra", kind="extra")])
    return viz.VizSource(client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))


async def test_a_restart_reuses_the_saved_chapter_list(monkeypatch):
    calls: list[str] = []
    first = _viz(monkeypatch, calls)
    rows = await first.get_chapter_metadata("/series/x")
    assert len(calls) == 1
    restarted = _viz(monkeypatch, calls)  # empty memory cache
    assert await restarted.get_chapter_metadata("/series/x") == rows
    assert await restarted.get_volume_map("/series/x") == {1.0: 1}
    assert len(calls) == 1  # nothing fetched after the "restart"


async def test_an_expired_saved_list_is_fetched_again(monkeypatch):
    from mangarr.sources import saved_metadata, viz

    calls: list[str] = []
    monkeypatch.setattr(viz, "CACHE_TTL", -1.0)
    await _viz(monkeypatch, calls).get_chapter_metadata("/series/x")
    await _viz(monkeypatch, calls).get_chapter_metadata("/series/x")
    assert len(calls) == 2
    monkeypatch.setattr(saved_metadata, "PRUNE_AFTER", 0.0)
    assert saved_metadata.saved_metadata.prune() == 1


async def test_a_broken_saved_list_file_never_stops_a_fetch(tmp_path, monkeypatch):
    from mangarr.sources import saved_metadata

    bad = tmp_path / "not-a-folder"
    bad.write_text("x")
    monkeypatch.setattr(saved_metadata, "saved_metadata", saved_metadata.SavedMetadata(bad / "m.db"))
    calls: list[str] = []
    assert len(await _viz(monkeypatch, calls).get_chapter_metadata("/series/x")) == 2
    assert saved_metadata.saved_metadata._off


def test_unused_saved_fingerprints_are_pruned(tmp_path):
    import sqlite3

    from mangarr.library.matcher import SavedSignatures

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)  # a cache from before used_day existed
    old.execute("CREATE TABLE signatures (path TEXT PRIMARY KEY, ino INTEGER NOT NULL,"
                " size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, value TEXT)")
    old.execute("INSERT INTO signatures VALUES ('/a.cbz', 1, 2, 3, NULL)")
    old.commit()
    old.close()
    saved = SavedSignatures(path)
    assert saved.prune() == 0  # existing entries count as used today
    f = tmp_path / "b.cbz"
    f.write_bytes(b"x")
    saved.put(str(f), f.stat(), [[1, 2]])
    saved._db().execute("UPDATE signatures SET used_day = used_day - 90 WHERE path = '/a.cbz'")
    saved._db().execute("UPDATE signatures SET used_day = used_day - 90 WHERE path = ?", (str(f),))
    assert saved.get(str(f), f.stat())[0]  # a hit marks it used again
    assert saved.prune() == 1
    assert saved.get(str(f), f.stat())[0]
    g = tmp_path / "c.cbz"
    g.write_bytes(b"y")
    saved.put(str(g), g.stat(), None)
    saved._db().execute("UPDATE signatures SET used_day = used_day - 5 WHERE path = ?", (str(f),))
    assert saved.prune(max_entries=1) == 1  # over the ceiling: least recently used goes
    assert not saved.get(str(f), f.stat())[0] and saved.get(str(g), g.stat())[0]
    saved.close()


async def test_maintenance_prunes_the_saved_caches(monkeypatch):
    from mangarr.jobs import maintenance_jobs
    from mangarr.library import matcher
    from mangarr.sources import saved_metadata

    pruned = []
    monkeypatch.setattr(matcher.saved_signatures, "prune", lambda: pruned.append("sig") or 0)
    monkeypatch.setattr(saved_metadata.saved_metadata, "prune", lambda: pruned.append("lists") or 0)
    maintenance_jobs._prune_saved_caches()
    assert pruned == ["sig", "lists"]
