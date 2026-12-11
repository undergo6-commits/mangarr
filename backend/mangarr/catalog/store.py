"""catalog.db: connection handling and versioned schema migrations.

The catalog uses the standard library's sqlite3 (run in worker threads)
rather than the app's SQLAlchemy engine: it is a separate file with its own
schema version (``PRAGMA user_version``), and keeping it free of the
operational models is what lets it move to its own service later.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, TypeVar

T = TypeVar("T")

BUSY_TIMEOUT_MS = 30_000

# Each step runs once, in order, inside one transaction with the version
# bump. Never edit a released step: add a new one.
GLOBAL_CHANGES = "*"

# table -> how to find the series of a row ("{r}" is NEW or OLD)
_CHANGE_SOURCES = {
    "catalog_series": "{r}.uuid",
    "catalog_external_ids": "{r}.series_uuid",
    "catalog_provider_series": "{r}.series_uuid",
    "catalog_releases": "(SELECT series_uuid FROM catalog_provider_series WHERE id={r}.provider_series_id)",
    "catalog_chapters": "{r}.series_uuid",
    "catalog_mappings": "(SELECT series_uuid FROM catalog_chapters WHERE uuid={r}.chapter_uuid)",
    "catalog_unresolved": ("(SELECT ps.series_uuid FROM catalog_releases rel JOIN catalog_provider_series ps"
                           " ON ps.id=rel.provider_series_id WHERE rel.id={r}.release_id)"),
    "catalog_decisions": "{r}.series_uuid",
    "catalog_collection": "{r}.series_uuid",
    "catalog_redirects": "'" + GLOBAL_CHANGES + "'",
    "catalog_providers": "'" + GLOBAL_CHANGES + "'",
    # "deferred:<uuid>", "notes:<uuid>" are one series'; other keys (settings) all
    "meta": ("(CASE WHEN instr({r}.key, ':') > 0 THEN substr({r}.key, instr({r}.key, ':') + 1)"
             " ELSE '" + GLOBAL_CHANGES + "' END)"),
}


def _change_triggers() -> list[str]:
    """One line per trigger (the migration runner splits statements at a
    line ending in ';')."""
    def bump(expr: str) -> str:
        return (f"INSERT INTO catalog_changes (series_uuid, seq) SELECT u, 1 FROM (SELECT {expr} AS u)"
                " WHERE u IS NOT NULL ON CONFLICT (series_uuid) DO UPDATE SET seq=seq+1;")

    out = []
    for table, expr in _CHANGE_SOURCES.items():
        for event, rows in (("INSERT", ["NEW"]), ("UPDATE", ["OLD", "NEW"]), ("DELETE", ["OLD"])):
            body = " ".join(bump(expr.format(r=r)) for r in rows)
            out.append(f"CREATE TRIGGER tr_changes_{table}_{event.lower()} AFTER {event} ON {table}"
                       f" BEGIN {body} END;")
    return out


MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    -- A work. uuid is the permanent identity; external IDs may change.
    CREATE TABLE catalog_series (
        uuid            TEXT PRIMARY KEY,
        title           TEXT NOT NULL DEFAULT '',
        native_title    TEXT NOT NULL DEFAULT '',
        english_title   TEXT NOT NULL DEFAULT '',
        romanized_title TEXT NOT NULL DEFAULT '',
        media_type      TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT '',
        year            INTEGER,
        identity_state  TEXT NOT NULL DEFAULT 'auto',   -- auto | manual
        revision        INTEGER NOT NULL DEFAULT 1,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    );

    -- Merged identities keep resolving: old uuid -> surviving uuid.
    CREATE TABLE catalog_redirects (
        old_uuid   TEXT PRIMARY KEY,
        new_uuid   TEXT NOT NULL,
        reason     TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );

    CREATE TABLE catalog_aliases (
        series_uuid TEXT NOT NULL REFERENCES catalog_series(uuid) ON DELETE CASCADE,
        alias       TEXT NOT NULL,              -- original string
        norm        TEXT NOT NULL,              -- lookup key only
        language    TEXT NOT NULL DEFAULT '',
        source      TEXT NOT NULL DEFAULT '',
        verification TEXT NOT NULL DEFAULT 'auto',
        PRIMARY KEY (series_uuid, norm, source)
    );
    CREATE INDEX ix_catalog_aliases_norm ON catalog_aliases (norm);

    -- Not unique across series on purpose: conflicts are recorded, not
    -- prevented, and resolved by review.
    CREATE TABLE catalog_external_ids (
        series_uuid  TEXT NOT NULL REFERENCES catalog_series(uuid) ON DELETE CASCADE,
        namespace    TEXT NOT NULL,             -- mangabaka | mangaupdates | anilist | ...
        external_id  TEXT NOT NULL,
        verification TEXT NOT NULL DEFAULT 'auto',  -- auto | manual | rejected
        evidence     TEXT NOT NULL DEFAULT '',
        first_seen   TEXT NOT NULL,
        last_verified TEXT NOT NULL,
        PRIMARY KEY (series_uuid, namespace, external_id)
    );
    CREATE INDEX ix_catalog_external_ids_lookup ON catalog_external_ids (namespace, external_id);

    CREATE TABLE catalog_providers (
        key          TEXT PRIMARY KEY,          -- e.g. mangadex, suwa-123456
        display_name TEXT NOT NULL DEFAULT '',
        first_seen   TEXT NOT NULL,
        last_success TEXT
    );

    -- A provider's entry for a work.
    CREATE TABLE catalog_provider_series (
        id                 INTEGER PRIMARY KEY,
        series_uuid        TEXT NOT NULL REFERENCES catalog_series(uuid) ON DELETE CASCADE,
        provider_key       TEXT NOT NULL REFERENCES catalog_providers(key),
        external_series_id TEXT NOT NULL,
        title              TEXT NOT NULL DEFAULT '',
        url                TEXT NOT NULL DEFAULT '',
        last_attempt       TEXT,
        last_success       TEXT,
        UNIQUE (series_uuid, provider_key, external_series_id)
    );

    -- One listed release (one copy of a chapter on one provider). The
    -- original label is NULL when the provider never exposed it as text.
    CREATE TABLE catalog_releases (
        id                  INTEGER PRIMARY KEY,
        provider_series_id  INTEGER NOT NULL REFERENCES catalog_provider_series(id) ON DELETE CASCADE,
        external_release_id TEXT NOT NULL,
        raw_label           TEXT,
        raw_name            TEXT,
        title               TEXT NOT NULL DEFAULT '',
        volume_label        TEXT,
        parsed_number       REAL,
        provider_order      INTEGER,
        language            TEXT NOT NULL DEFAULT '',
        group_name          TEXT NOT NULL DEFAULT '',
        url                 TEXT NOT NULL DEFAULT '',
        listed              INTEGER NOT NULL DEFAULT 1,  -- in the latest complete list
        first_seen          TEXT NOT NULL,
        last_seen           TEXT NOT NULL,
        revision            INTEGER NOT NULL DEFAULT 1,
        UNIQUE (provider_series_id, external_release_id)
    );

    -- One fetch of a provider's list, successful or not.
    CREATE TABLE catalog_observations (
        id                 INTEGER PRIMARY KEY,
        provider_series_id INTEGER NOT NULL REFERENCES catalog_provider_series(id) ON DELETE CASCADE,
        observed_at        TEXT NOT NULL,
        outcome            TEXT NOT NULL,         -- complete | partial | cached | failed
        release_count      INTEGER NOT NULL DEFAULT 0,
        error              TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX ix_catalog_observations_ps ON catalog_observations (provider_series_id, observed_at);

    -- A chapter of the work, independent of any provider's numbering.
    -- label is text ("1.10" and "1.1" are different labels); sort_key orders.
    CREATE TABLE catalog_chapters (
        uuid        TEXT PRIMARY KEY,
        series_uuid TEXT NOT NULL REFERENCES catalog_series(uuid) ON DELETE CASCADE,
        label       TEXT NOT NULL,
        sort_key    REAL NOT NULL,
        title       TEXT NOT NULL DEFAULT '',
        kind        TEXT NOT NULL DEFAULT 'unknown',  -- main | extra | prologue_epilogue | non_story | unknown
        state       TEXT NOT NULL DEFAULT 'proposed', -- proposed | confirmed | rejected
        decided_by  TEXT NOT NULL DEFAULT 'auto',     -- auto | manual
        revision    INTEGER NOT NULL DEFAULT 1,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        UNIQUE (series_uuid, label)
    );
    CREATE INDEX ix_catalog_chapters_order ON catalog_chapters (series_uuid, sort_key);

    -- Release <-> chapter, many-to-many.
    CREATE TABLE catalog_mappings (
        id                INTEGER PRIMARY KEY,
        release_id        INTEGER NOT NULL REFERENCES catalog_releases(id) ON DELETE CASCADE,
        chapter_uuid      TEXT NOT NULL REFERENCES catalog_chapters(uuid) ON DELETE CASCADE,
        relation          TEXT NOT NULL DEFAULT 'exact', -- exact | offset | split_part | combined | partial | extra
        part_index        INTEGER,
        state             TEXT NOT NULL DEFAULT 'proposed', -- proposed | confirmed | rejected | conflicting | unresolved
        method            TEXT NOT NULL DEFAULT '',
        evidence          TEXT NOT NULL DEFAULT '{}',
        algorithm_version INTEGER NOT NULL DEFAULT 1,
        decided_by        TEXT NOT NULL DEFAULT 'auto',
        revision          INTEGER NOT NULL DEFAULT 1,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        UNIQUE (release_id, chapter_uuid)
    );
    CREATE INDEX ix_catalog_mappings_chapter ON catalog_mappings (chapter_uuid);

    -- Releases the catalog could not place, and why.
    CREATE TABLE catalog_unresolved (
        release_id INTEGER PRIMARY KEY REFERENCES catalog_releases(id) ON DELETE CASCADE,
        reason     TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    -- Every manual decision (and its revocation), newest last.
    CREATE TABLE catalog_decisions (
        id          INTEGER PRIMARY KEY,
        entity_type TEXT NOT NULL,
        entity_id   TEXT NOT NULL,
        action      TEXT NOT NULL,
        before      TEXT NOT NULL DEFAULT '{}',
        after       TEXT NOT NULL DEFAULT '{}',
        decided_by  TEXT NOT NULL DEFAULT 'user',
        reason      TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL,
        revoked_at  TEXT
    );
    CREATE INDEX ix_catalog_decisions_entity ON catalog_decisions (entity_type, entity_id);
    """,
    # 2: provider entries the series no longer links (e.g. after Fix Match
    # with relinking) stay as history but stop taking part in proposals;
    # decisions are listed per series
    """
    ALTER TABLE catalog_provider_series ADD COLUMN active INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE catalog_decisions ADD COLUMN series_uuid TEXT NOT NULL DEFAULT '';
    CREATE INDEX ix_catalog_decisions_series ON catalog_decisions (series_uuid, id);
    """,
    # 3 (Batch 2.5): the last full collection of a series, kept apart from
    # the series link so "linked" never stands in for "collected"
    """
    CREATE TABLE catalog_collection (
        series_uuid   TEXT PRIMARY KEY,
        collected_at  TEXT NOT NULL,
        outcome       TEXT NOT NULL,              -- complete | partial | failed
        sources_total INTEGER NOT NULL DEFAULT 0,
        sources_ok    INTEGER NOT NULL DEFAULT 0,
        detail        TEXT NOT NULL DEFAULT ''
    );
    """,
    # 4 (Batch 4): what the automatic rules would confirm (shadow mode), to be
    # compared with your decisions before they go live
    """
    CREATE TABLE catalog_shadow (
        release_id    INTEGER PRIMARY KEY REFERENCES catalog_releases(id) ON DELETE CASCADE,
        series_uuid   TEXT NOT NULL,
        chapter_label TEXT NOT NULL,
        rule          TEXT NOT NULL,
        why           TEXT NOT NULL DEFAULT '',
        rule_version  INTEGER NOT NULL,
        first_seen    TEXT NOT NULL
    );
    CREATE INDEX ix_catalog_shadow_series ON catalog_shadow (series_uuid);
    """,
    # 5 (fork, performance): a change counter per series, kept by triggers so
    # every write path counts (the app, repairs, hand-run fixes). The Catalog
    # overview recalculates only series whose counter moved; '*' counts
    # changes that can affect every series (merges, providers, settings).
    """
    CREATE TABLE catalog_changes (
        series_uuid TEXT PRIMARY KEY NOT NULL,
        seq         INTEGER NOT NULL
    );
    """ + "\n".join(_change_triggers()) + "\n",
]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CatalogStore:
    """catalog.db. Reads may run concurrently; writes are serialized."""

    def __init__(self, path: Path, *, wal: bool = True) -> None:
        self.path = Path(path)
        self.wal = wal
        self._write_lock = threading.Lock()
        self._ready = False
        self._ready_lock = threading.Lock()
        # Fork: a read inside another read on the same thread reuses its
        # connection (see read()).
        self._local = threading.local()

    # ------------------------------------------------------------ plumbing

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute(f"PRAGMA journal_mode={'WAL' if self.wal else 'DELETE'}")
        conn.execute("PRAGMA foreign_keys=ON")
        # FULL even with WAL: a power cut must not lose a committed decision
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def ensure_schema(self) -> int:
        with self._ready_lock:
            conn = self._connect()
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > len(MIGRATIONS):
                    raise RuntimeError(
                        f"catalog.db schema {version} is newer than this Mangarr ({len(MIGRATIONS)})"
                    )
                for step in range(version, len(MIGRATIONS)):
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in _statements(MIGRATIONS[step]):
                            conn.execute(statement)
                        conn.execute(f"PRAGMA user_version={step + 1}")
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('install_namespace', ?)",
                    (str(uuid.uuid4()),),
                )
                conn.execute("COMMIT")
                self._ready = True
                return len(MIGRATIONS)
            finally:
                conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A connection for reading. Fork: a read opened while another read
        is open on the same thread shares its connection, so a pass over many
        series (wrapped in one outer read) opens catalog.db once instead of
        several times per series. Connections are in autocommit mode, so each
        statement still sees the latest committed data."""
        if not self._ready:
            self.ensure_schema()
        shared = getattr(self._local, "conn", None)
        if shared is not None:
            yield shared
            return
        conn = self._connect()
        self._local.conn = conn
        try:
            yield conn
        finally:
            self._local.conn = None
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """One short transaction. Never do network I/O inside it."""
        if not self._ready:
            self.ensure_schema()
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()

    async def run(self, fn: Callable[..., T], *args) -> T:
        """Run blocking catalog work off the event loop."""
        return await asyncio.to_thread(fn, *args)

    # ------------------------------------------------------------- helpers

    def namespace(self) -> uuid.UUID:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='install_namespace'").fetchone()
        return uuid.UUID(row["value"])

    def resolve_uuid(self, conn: sqlite3.Connection, series_uuid: str) -> str:
        """Follow merge redirects to the surviving series."""
        seen: set[str] = set()
        current = series_uuid
        while current not in seen:
            seen.add(current)
            row = conn.execute(
                "SELECT new_uuid FROM catalog_redirects WHERE old_uuid=?", (current,)
            ).fetchone()
            if row is None:
                return current
            current = row["new_uuid"]
        return current  # a cycle: stop where it started repeating

    def backup_to(self, dest: Path) -> None:
        """Consistent copy while the catalog may be in use (SQLite backup API,
        so WAL contents are included)."""
        if not self._ready:
            self.ensure_schema()
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = self._connect()
        try:
            out = sqlite3.connect(dest)
            try:
                src.backup(out)
            finally:
                out.close()
        finally:
            src.close()


def _statements(script: str) -> list[str]:
    out, buf = [], []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            out.append("\n".join(buf))
            buf = []
    if buf:
        out.append("\n".join(buf))
    return out
