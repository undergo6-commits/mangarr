"""Fork: performance baseline on a fake library (PERF-01).

Builds a throwaway library in a temporary folder (nothing touches your real
data), then times the operations the performance review named:

- full Catalog overview (what the Catalog page shows),
- one series' overview row (after answering one question),
- one series' readiness,
- the Catalog page's poll size (full vs summary),
- the duplicate-page check a download runs against the series' other files.

For each it reports the time taken, how many queries hit mangarr.db, how many
times catalog.db was opened, and for the file check how many file system
calls were made. Run it before and after a change and compare.

    python scripts/perf_baseline.py                      # 300 series x 150 chapters
    python scripts/perf_baseline.py --series 1000 --archives 1000 --json out.json
    python scripts/perf_baseline.py --library /mnt/smb/perf-test   # file check on a share

It needs the backend installed (pip install -e backend). Synthetic numbers
compare one version of the code with another; they are not your VM's real
timings.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import shutil
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path


def _parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--series", type=int, default=300, help="series in the fake library (default 300)")
    p.add_argument("--chapters", type=int, default=150, help="chapters per series (default 150)")
    p.add_argument("--archives", type=int, default=500,
                   help="CBZ files for the duplicate-page check (default 500)")
    p.add_argument("--library", type=Path, default=None,
                   help="folder for the test CBZs (default: the temp folder); point it at a share "
                        "to measure network storage. A new subfolder is made and removed afterwards.")
    p.add_argument("--repeat", type=int, default=3, help="runs per timing; the median is reported")
    p.add_argument("--json", type=Path, default=None, help="also write the results to this file")
    return p.parse_args()


# ------------------------------------------------------------------ counters

class Counters:
    def __init__(self) -> None:
        self.sql = 0
        self.catalog_opens = 0
        self.fs: dict[str, int] = {}

    def reset(self) -> None:
        self.sql = 0
        self.catalog_opens = 0
        self.fs = {}


COUNT = Counters()


def _install_counters() -> None:
    from sqlalchemy import event

    from mangarr import db
    from mangarr.catalog.store import CatalogStore

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def _sql(*_args, **_kwargs):
        COUNT.sql += 1

    original = CatalogStore._connect

    def counted(self):
        COUNT.catalog_opens += 1
        return original(self)

    CatalogStore._connect = counted


@contextmanager
def _count_fs():
    """Count os.open / os.stat / os.lstat while the block runs (all threads)."""
    names = ("open", "stat", "lstat")
    saved = {n: getattr(os, n) for n in names}

    def wrap(name, fn):
        def inner(*a, **k):
            COUNT.fs[name] = COUNT.fs.get(name, 0) + 1
            return fn(*a, **k)
        return inner

    for n in names:
        setattr(os, n, wrap(n, saved[n]))
    try:
        yield
    finally:
        for n, fn in saved.items():
            setattr(os, n, fn)


def _median(values: list[float]) -> float:
    s = sorted(values)
    return s[len(s) // 2]


async def _measure(label: str, fn, repeat: int, results: dict, *, fs: bool = False, before=None) -> None:
    times = []
    for _ in range(repeat):
        if before:
            before()
        COUNT.reset()
        started = time.perf_counter()
        if fs:
            with _count_fs():
                await fn()
        else:
            await fn()
        times.append(time.perf_counter() - started)
    entry = {"seconds": round(_median(times), 4), "mangarr_db_queries": COUNT.sql,
             "catalog_db_opens": COUNT.catalog_opens}
    if fs:
        entry["file_calls"] = dict(sorted(COUNT.fs.items()))
    results[label] = entry
    extra = f"  files {entry['file_calls']}" if fs else ""
    print(f"  {label:<38} {entry['seconds']:>9.3f}s  queries {COUNT.sql:>6}  "
          f"catalog opens {COUNT.catalog_opens:>6}{extra}", flush=True)


# --------------------------------------------------------------- fake library

def _build_catalog(n_series: int, n_chapters: int) -> list[tuple[str, bool]]:
    """Two sources per series agreeing on 1..n. Every 5th series keeps its
    open question (not confirmed); the rest are confirmed and fully checked."""
    from mangarr.catalog import review
    from mangarr.catalog.observations import ProviderObs, ReleaseObs, SeriesRef, record
    from mangarr.catalog.readiness import record_collection
    from mangarr.catalog.service import get_catalog

    store = get_catalog().store
    store.ensure_schema()
    out = []
    for i in range(n_series):
        def source(key: str) -> ProviderObs:
            return ProviderObs(provider_key=key, external_series_id=f"{key}-{i}", outcome="complete", releases=[
                ReleaseObs(external_release_id=f"{key}-{i}-{n}", parsed_number=float(n), raw_label=str(n))
                for n in range(1, n_chapters + 1)])
        uuid = record(store, SeriesRef(i + 1, title=f"Series {i:05d}", mangaupdates_id=100_000 + i),
                      [source("mangadex"), source("suwa-1")])
        record_collection(store, uuid, "complete", 2, 2)
        questions = i % 5 == 0
        if not questions:
            for pattern in review.patterns(store, uuid):
                review.decide_pattern(store, uuid, pattern["key"], accept=True)
        out.append((uuid, questions))
    return out


async def _build_main(tmp: Path, catalog: list[tuple[str, bool]], n_chapters: int) -> list[int]:
    from sqlalchemy import insert, select

    from mangarr.db import init_db, session_scope
    from mangarr.models import Chapter, RootFolder, Series

    await init_db()
    async with session_scope() as session:
        root = RootFolder(path=str(tmp / "library"))
        session.add(root)
        await session.flush()
        await session.execute(insert(Series), [
            {"title": f"Series {i:05d}", "sort_title": f"series {i:05d}", "root_folder_id": root.id,
             "catalog_uuid": uuid, "catalog_controlled": i % 2 == 0}
            for i, (uuid, _) in enumerate(catalog)])
        ids = list((await session.scalars(select(Series.id).order_by(Series.id))).all())
        rows = []
        for sid in ids:
            # 80% downloaded; managed series also get a wanted chapter no site lists
            for n in range(1, n_chapters + 1):
                rows.append({"series_id": sid, "number": float(n), "downloaded": n <= n_chapters * 0.8,
                             "monitored": True})
            rows.append({"series_id": sid, "number": float(n_chapters + 50), "monitored": True})
        for start in range(0, len(rows), 20_000):
            await session.execute(insert(Chapter), rows[start:start + 20_000])
        await session.commit()
    return ids


def _build_archives(folder: Path, count: int) -> list[tuple[float, str]]:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for n in range(1, count + 1):
        path = folder / f"Series Ch.{n:04d}.cbz"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
            for page in range(3):
                zf.writestr(f"{page:03d}.jpg", f"chapter {n} page {page}".encode())
        out.append((float(n), str(path)))
    return out


async def _main_db_timings(ids: list[int], repeat: int, results: dict) -> None:
    """mangarr.db lookups that run often: download queue, Wanted page, one
    series' history, downloads and issues. Fills history (3 events per
    chapter) and downloads (1 per downloaded chapter) first."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import insert, select, text

    from mangarr.db import session_scope
    from mangarr.models import Chapter, Download, DownloadKind, DownloadStatus, HistoryEvent, LibraryIssue

    now = datetime.now(timezone.utc)
    async with session_scope() as session:
        chapters = (await session.execute(select(Chapter.id, Chapter.series_id, Chapter.downloaded))).all()
        history, downloads, issues = [], [], []
        for i, c in enumerate(chapters):
            when = now - timedelta(minutes=i)
            for event in ("grabbed", "imported", "renamed"):
                history.append({"series_id": c.series_id, "chapter_id": c.id, "event": event, "created_at": when})
            if c.downloaded:
                downloads.append({"series_id": c.series_id, "chapter_id": c.id, "kind": DownloadKind.DIRECT,
                                  "status": DownloadStatus.DONE, "updated_at": when})
            if i % 50 == 0:
                issues.append({"key": f"k{i}", "series_id": c.series_id, "chapter_id": c.id, "kind": "title",
                               "file_path": "/x", "field": "Title", "title": "t", "detail": "d"})
        for rows, model in ((history, HistoryEvent), (downloads, Download), (issues, LibraryIssue)):
            for start in range(0, len(rows), 20_000):
                await session.execute(insert(model), rows[start:start + 20_000])
        await session.commit()
    print(f"  (mangarr.db: {len(chapters)} chapters, {len(history)} history, {len(downloads)} downloads)",
          flush=True)
    sid = ids[len(ids) // 2]
    queries = {
        "download queue poll (every 10 s)":
            ("SELECT id FROM downloads WHERE kind = 'direct' AND status = 'queued'", {}),
        "wanted page count (every 15 s)":
            ("SELECT count(chapters.id) FROM chapters JOIN series ON series.id = chapters.series_id"
             " WHERE chapters.monitored = 1 AND chapters.downloaded = 0 AND chapters.excluded = 0"
             " AND series.monitored = 1 AND series.deletion_pending IS 0", {}),
        "one series' history":
            ("SELECT id FROM history WHERE series_id = :sid ORDER BY id DESC LIMIT 50", {"sid": sid}),
        "one series' downloads in flight":
            ("SELECT id FROM downloads WHERE series_id = :sid AND status IN ('queued', 'downloading')",
             {"sid": sid}),
        "one series' issues":
            ("SELECT id FROM library_issues WHERE series_id = :sid", {"sid": sid}),
    }
    for label, (sql, params) in queries.items():
        async def run(sql=sql, params=params):
            async with session_scope() as session:
                for _ in range(10):
                    (await session.execute(text(sql), params)).all()
        await _measure(f"db x10: {label}", run, repeat, results)


# ---------------------------------------------------------------------- main

async def main(args: argparse.Namespace) -> dict:
    from mangarr import catalog_bridge
    from mangarr.catalog.readiness import readiness
    from mangarr.catalog.service import get_catalog
    from mangarr.download import direct
    from mangarr.library import matcher

    tmp = Path(os.environ["MANGARR_DATA_DIR"])
    _install_counters()
    results: dict = {"series": args.series, "chapters_per_series": args.chapters, "archives": args.archives}

    print(f"Building a fake library: {args.series} series x {args.chapters} chapters ...", flush=True)
    started = time.perf_counter()
    catalog = _build_catalog(args.series, args.chapters)
    ids = await _build_main(tmp, catalog, args.chapters)
    print(f"  built in {time.perf_counter() - started:.1f}s", flush=True)

    print("Timings (median of %d):" % args.repeat, flush=True)
    async def whole_library():
        if hasattr(catalog_bridge, "_saved"):
            await catalog_bridge.refresh_overview(full=True)
        else:
            await catalog_bridge.refresh_overview()
    await _measure("catalog overview: whole library", whole_library, args.repeat, results)
    if hasattr(catalog_bridge, "_saved"):  # saved readiness (perf PR 5): the next check, nothing changed
        async def changed_only():
            await catalog_bridge.refresh_overview()
        await _measure("catalog overview: nothing changed", changed_only, args.repeat, results)
    data = catalog_bridge.overview()
    states: dict[str, int] = data["totals"]["states"]
    results["overview_states"] = states
    print(f"  overview states: {states}", flush=True)
    middle = ids[len(ids) // 2 + 1]  # a series with no open question

    async def one_row():
        await catalog_bridge.refresh_row(middle)
    await _measure("catalog overview: one series row", one_row, args.repeat, results)

    store = get_catalog().store
    uuid = catalog[ids.index(middle)][0]

    async def one_readiness():
        await asyncio.to_thread(readiness, store, uuid)
    await _measure("readiness: one series", one_readiness, args.repeat, results)

    full = len(json.dumps(catalog_bridge.overview(), default=str))
    summary = catalog_bridge.overview()
    summary.pop("series")
    small = len(json.dumps(summary, default=str))
    results["poll_bytes"] = {"full": full, "summary": small}
    print(f"  {'catalog page poll size':<38} full {full / 1024:.0f} KB, summary {small / 1024:.1f} KB "
          f"(the page asks every 3 s while a job runs)", flush=True)

    await _main_db_timings(ids, args.repeat, results)

    base = args.library or tmp
    folder = base / f"mangarr-perf-{os.getpid()}"
    try:
        existing = _build_archives(folder, args.archives)
        candidate = ((1, 1), (2, 2))  # matches nothing, so every file is checked
        dest = folder / "new.cbz"

        saved = getattr(matcher, "saved_signatures", None)  # perf PR 6: survives restarts

        def clear_cache():
            matcher._source_page_signature_cache._items.clear()
            if saved is not None:
                with saved._lock:
                    saved._db().execute("DELETE FROM signatures")

        def restart():
            matcher._source_page_signature_cache._items.clear()

        async def dup_check():
            await asyncio.to_thread(direct._find_duplicate_pages, existing, dest, candidate)
        await _measure(f"download duplicate check: cold ({args.archives} files)", dup_check, args.repeat,
                       results, fs=True, before=clear_cache)
        await _measure(f"download duplicate check: warm ({args.archives} files)", dup_check, args.repeat,
                       results, fs=True)
        if saved is not None:
            await _measure(f"download duplicate check: after restart ({args.archives} files)", dup_check,
                           args.repeat, results, fs=True, before=restart)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    results["peak_memory_mb"] = round(rss / 1024 if sys.platform != "darwin" else rss / 1024 / 1024, 1)
    print(f"  peak memory {results['peak_memory_mb']} MB", flush=True)
    return results


def run() -> None:
    args = _parse()
    tmp = Path(tempfile.mkdtemp(prefix="mangarr-perf-"))
    # before any mangarr import: the database engine reads this at import time
    os.environ["MANGARR_DATA_DIR"] = str(tmp)
    os.environ.setdefault("MANGARR_LOG_LEVEL", "WARNING")
    try:
        results = asyncio.run(main(args))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if args.json:
        args.json.write_text(json.dumps(results, indent=2))
        print(f"Wrote {args.json}")


if __name__ == "__main__":
    run()
