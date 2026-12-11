from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .config import config

# how long a writer waits for another connection's write lock before failing
# with "database is locked" (the sqlite3 driver's own default is 5s)
BUSY_TIMEOUT_MS = 60_000  # fork: 60s (was 30s)

engine = create_async_engine(config.db_url, echo=False)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    # WAL lets API reads and job reads proceed while a job writes, so only
    # writer-vs-writer contention is left for busy_timeout to absorb. The mode
    # is persistent in the file; an in-memory database answers "memory" and
    # stays as it is. busy_timeout goes first so the one-time switch to WAL
    # also waits out a lock instead of failing.
    cursor = dbapi_connection.cursor()
    cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    # MANGARR_SQLITE_WAL=false is the opt-out for network storage; it also
    # switches a database that is already in WAL back to the rollback journal.
    cursor.execute(f"PRAGMA journal_mode={'WAL' if config.sqlite_wal else 'DELETE'}")
    cursor.close()


SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """For background jobs that need their own session."""
    async with SessionLocal() as session:
        yield session


# columns added after a table already shipped — create_all won't alter
# existing tables, so they're added here (SQLite ALTER TABLE ADD COLUMN)
_COLUMN_MIGRATIONS: list[tuple[str, str, str, str | None]] = [
    # (table, column, type, unique index name or None)
    ("series", "search_title", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "search_templates", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "mangaupdates_id", "BIGINT", "ux_series_mangaupdates_id"),
    ("series", "folder_pinned", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("series", "metadata_refreshed_at", "DATETIME", None),
    ("chapters", "title_source", "VARCHAR NOT NULL DEFAULT ''", None),
    ("chapters", "volume_source", "VARCHAR NOT NULL DEFAULT ''", None),
    ("chapters", "title_locked", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("chapters", "volume_locked", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("chapters", "excluded", "BOOLEAN NOT NULL DEFAULT 0", None),
    # NULL means the chapter has not had source availability evaluated yet;
    # an empty string means a successful refresh found no direct source.
    ("chapters", "available_sources", "VARCHAR", None),
    ("series", "monitor_mode", "VARCHAR NOT NULL DEFAULT 'all'", None),
    ("series", "monitor_from", "FLOAT", None),
    ("series", "source_priority", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "blocked_sources", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "preferred_groups", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "blocked_groups", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "upgrades_enabled", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("series", "upgrade_cutoff", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "merge_volumes", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("series", "last_monitored_at", "DATETIME", None),
    ("chapters", "file_source", "VARCHAR NOT NULL DEFAULT ''", None),
    ("chapters", "file_group", "VARCHAR NOT NULL DEFAULT ''", None),
    ("chapters", "pdf_mapping", "VARCHAR NOT NULL DEFAULT ''", None),
    ("downloads", "release_group", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series_folders", "volume_offset", "INTEGER", None),
    # existing failures keep their 7-day block (they were never classified)
    ("downloads", "transient_error", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("downloads", "direct_install", "JSON", None),
    ("series", "provider_title", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "title_english", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "title_romaji", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "title_native", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "title_locked", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("series", "deletion_pending", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("library_issues", "public_id", "VARCHAR NOT NULL DEFAULT ''", "ux_library_issues_public_id"),
    ("library_issues", "revision", "VARCHAR NOT NULL DEFAULT ''", None),
    # fork: per-root-folder naming and default series types
    ("root_folders", "naming_template", "TEXT NOT NULL DEFAULT ''", None),
    ("root_folders", "naming_template_no_volume", "TEXT NOT NULL DEFAULT ''", None),
    ("root_folders", "content_types", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "chapter_list_mode", "VARCHAR NOT NULL DEFAULT ''", None),
    # fork: the metadata entry the user confirmed as right ("mangaupdates:123")
    ("series", "match_confirmed", "VARCHAR NOT NULL DEFAULT ''", None),
    # fork: the source a root folder's files came from ("" = automatic)
    ("root_folders", "origin_source", "VARCHAR NOT NULL DEFAULT ''", None),
    # fork: automatic identity check (catalog_identity.py)
    ("series", "mangabaka_id", "BIGINT", None),
    ("series", "identity_state", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "identity_key", "VARCHAR NOT NULL DEFAULT ''", None),
    ("series", "identity_detail", "TEXT NOT NULL DEFAULT ''", None),
    ("series", "identity_checked_at", "DATETIME", None),
    # fork: scanlation groups the linked sources list for this chapter number
    # (newline-separated); display only, see release_groups.py
    ("chapters", "listed_groups", "TEXT NOT NULL DEFAULT ''", None),
    # Fork: catalog links (catalog.db is a separate file; see catalog/)
    ("series", "catalog_uuid", "VARCHAR", None),
    ("chapters", "canonical_uuid", "VARCHAR", None),
    ("series", "catalog_controlled", "BOOLEAN NOT NULL DEFAULT 0", None),
    ("chapters", "catalog_link", "VARCHAR NOT NULL DEFAULT ''", None),
    # catalog file check: result of the last check (JSON; see catalog_bridge.check_series_files)
    ("chapters", "file_check", "TEXT NOT NULL DEFAULT ''", None),
]

# Chapters mangarr downloaded before file provenance was tracked: the latest
# "imported" history event whose path is still the chapter's file names the
# source. Runs once, when the file_source column is first added.
_BACKFILL_FILE_SOURCE = """
UPDATE chapters SET file_source = COALESCE((
    SELECT h.source_name FROM history h
    WHERE h.chapter_id = chapters.id AND h.event = 'imported'
      AND h.detail = chapters.file_path
    ORDER BY h.id DESC LIMIT 1
), '')
WHERE downloaded = 1 AND file_path != ''
"""

# Existing series titles all originated from the metadata provider. Runs once
# when provider_title is first added.
_BACKFILL_PROVIDER_TITLE = """
UPDATE series SET provider_title = title
WHERE provider_title = ''
"""


# Fork (performance): indexes for lookups that read a whole table before.
# Found by running EXPLAIN QUERY PLAN on every statement the test suite
# issues; each one serves frequent or per-series queries (the download queue
# every 10 s, the Wanted page, a series' history, downloads and issues).
# Only adds indexes: no data changes; building them once takes seconds.
# (index, table, columns, partial-index condition or "")
_INDEXES = [
    # download queue: kind + status (process_direct_queue, queue page)
    ("ix_downloads_kind_status", "downloads", "kind, status", ""),
    # status alone, with age (stalled / recent failures)
    ("ix_downloads_status_updated", "downloads", "status, updated_at", ""),
    # one series' downloads (in flight, failed, by source)
    ("ix_downloads_series_status", "downloads", "series_id, status", ""),
    ("ix_history_series", "history", "series_id, id", ""),
    ("ix_history_chapter", "history", "chapter_id", ""),
    ("ix_history_event_created", "history", "event, created_at", ""),
    # hourly cleanup of old history
    ("ix_history_created", "history", "created_at", ""),
    ("ix_library_issues_series", "library_issues", "series_id", ""),
    ("ix_library_issues_chapter", "library_issues", "chapter_id", ""),
    # recent-release checks
    ("ix_chapters_released_at", "chapters", "released_at", ""),
    # Wanted page (polled every 15 s): only wanted chapters are in the index
    ("ix_chapters_wanted", "chapters", "series_id", "monitored = 1 AND downloaded = 0 AND excluded = 0"),
]


async def init_db() -> None:
    from . import models  # noqa: F401 — register mappings

    config.data_dir.mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)
        for table, column, col_type, index in _COLUMN_MIGRATIONS:
            info = await conn.exec_driver_sql(f"PRAGMA table_info({table})")
            if column not in {row[1] for row in info.fetchall()}:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"
                )
                if (table, column) == ("chapters", "file_source"):
                    await conn.exec_driver_sql(_BACKFILL_FILE_SOURCE)
                if (table, column) == ("series", "provider_title"):
                    await conn.exec_driver_sql(_BACKFILL_PROVIDER_TITLE)
            if (table, column) == ("library_issues", "public_id"):
                await conn.exec_driver_sql(
                    "UPDATE library_issues SET public_id = lower(hex(randomblob(16))) "
                    "WHERE public_id = ''"
                )
            if index:
                await conn.exec_driver_sql(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {table} ({column})"
                )
        # Fork: the queue hides failures that a newer download replaced
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_downloads_chapter_id ON downloads (chapter_id, id)"
        )
        for name, table, columns, where in _INDEXES:
            # a very old database may not have every column yet: skip, never fail startup
            info = await conn.exec_driver_sql(f"PRAGMA table_info({table})")
            have = {row[1] for row in info.fetchall()}
            if all(c.strip() in have for c in columns.split(",")):
                await conn.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})"
                    + (f" WHERE {where}" if where else ""))
