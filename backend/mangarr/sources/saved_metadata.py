"""Fork (performance): chapter/volume lists from metadata-only sources
(Wikipedia, Viz) kept on disk for their 24-hour lifetime, so a restart
doesn't fetch every series' list again on the next new-chapter check.

A small SQLite file in the data folder (``metadata-cache.db``, about 5 MB
for 500 series' lists); it can be deleted at any time. Size is bounded by
the number of series, and lists expired over a week are pruned. Any error turns it off for this run and the source
simply fetches as before.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .base import ChapterMetadata

log = logging.getLogger(__name__)

# rows that expired this long ago are deleted by maintenance
PRUNE_AFTER = 7 * 24 * 3600.0


class SavedMetadata:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._conn = None
        self._lock = threading.Lock()
        self._off = False

    def _db(self):
        if self._conn is None:
            import sqlite3

            path = self._path
            if path is None:
                from ..config import config

                path = config.data_dir / "metadata-cache.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")  # a lost entry only means one re-fetch
            conn.execute("CREATE TABLE IF NOT EXISTS lists (source TEXT NOT NULL, external_id TEXT NOT NULL,"
                         " expires REAL NOT NULL, rows TEXT NOT NULL, PRIMARY KEY (source, external_id))")
            self._conn = conn
        return self._conn

    def _failed(self, exc: Exception) -> None:
        self._off = True
        log.warning("saved chapter lists turned off for this run: %s", exc)

    def get(self, source: str, external_id: str) -> tuple[float, list[ChapterMetadata]] | None:
        """(seconds left, rows) while the saved list is still fresh."""
        if self._off:
            return None
        try:
            with self._lock:
                row = self._db().execute("SELECT expires, rows FROM lists WHERE source=? AND external_id=?",
                                         (source, external_id)).fetchone()
            if row is None:
                return None
            left = row[0] - time.time()
            if left <= 0:
                return None
            return left, [ChapterMetadata(source, number, volume, title, kind, url)
                          for number, volume, title, kind, url in json.loads(row[1])]
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)
            return None

    def put(self, source: str, external_id: str, rows: list[ChapterMetadata], ttl: float) -> None:
        if self._off:
            return
        try:
            # compact: one short list per row (the source name is the key)
            data = json.dumps([[r.number, r.volume, r.title, r.kind, r.url] for r in rows],
                              separators=(",", ":"))
            with self._lock:
                self._db().execute(
                    "INSERT INTO lists (source, external_id, expires, rows) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (source, external_id) DO UPDATE SET expires=excluded.expires,"
                    " rows=excluded.rows",
                    (source, external_id, time.time() + ttl, data))
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)

    def prune(self) -> int:
        """Delete lists that expired a while ago (series no longer checked)."""
        if self._off:
            return 0
        try:
            with self._lock:
                return self._db().execute("DELETE FROM lists WHERE expires < ?",
                                          (time.time() - PRUNE_AFTER,)).rowcount
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)
            return 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


saved_metadata = SavedMetadata()


def cached_list(memory: dict, source: str, external_id: str) -> list[ChapterMetadata] | None:
    """Look in the source's memory cache, then on disk (which refills memory)."""
    hit = memory.get(external_id)
    if hit and hit[0] > time.monotonic():
        return list(hit[1])
    saved = saved_metadata.get(source, external_id)
    if saved is None:
        return None
    left, rows = saved
    memory[external_id] = (time.monotonic() + left, rows)
    return list(rows)


def remember_list(memory: dict, source: str, external_id: str, rows: list[ChapterMetadata],
                  ttl: float) -> None:
    memory[external_id] = (time.monotonic() + ttl, rows)
    saved_metadata.put(source, external_id, rows, ttl)
