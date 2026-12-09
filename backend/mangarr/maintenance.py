"""Fork: database maintenance — backups, restore, compaction, integrity
checks and history cleanup.

Backups use SQLite's online backup API, so they are consistent while the app
keeps running (WAL mode). A restore is never applied to the live database:
the chosen backup is staged as ``restore_pending.zip`` and swapped in by
``apply_pending_restore()`` at the next start, before anything opens the
database; the API then restarts the process (Docker's restart policy brings
it straight back).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import config

log = logging.getLogger(__name__)

DB_NAME = "mangarr.db"
# Fork: learned catalog knowledge (catalog/catalog.db). Backed up with the
# database; the replaceable MangaBaka snapshot is not (it can be re-imported).
CATALOG_DB = "catalog.db"
PENDING_RESTORE = "restore_pending.zip"
# small top-level files kept alongside the database (API key, browser login)
EXTRA_FILE_LIMIT = 5 * 1024 * 1024
# Review M-05: the only files a restore may write next to the database.
# Anything else in an (older or hand-made) backup zip is skipped.
RESTORABLE_EXTRAS = {"api_key", "browser_login.json", "environment_login.json"}
# a backup zip is a database plus a few small files
MAX_BACKUP_ENTRIES = 20
BACKUP_RE = re.compile(r"^mangarr_backup_(\d{8}_\d{6})(?:_\d+)?_(scheduled|manual|pre-restore|uploaded)\.zip$")
REQUIRED_TABLES = {"series", "chapters", "settings", "root_folders"}


def backup_dir() -> Path:
    path = config.data_dir / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class BackupInfo:
    name: str
    kind: str
    created_at: datetime
    size: int


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _unique_dest(kind: str) -> Path:
    """A new backup path; backups made within the same second get _1, _2…"""
    stamp = _stamp()
    dest = backup_dir() / f"mangarr_backup_{stamp}_{kind}.zip"
    n = 0
    while dest.exists():
        n += 1
        dest = backup_dir() / f"mangarr_backup_{stamp}_{n}_{kind}.zip"
    return dest


def _parse(path: Path) -> BackupInfo | None:
    match = BACKUP_RE.match(path.name)
    if not match:
        return None
    created = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").astimezone()
    return BackupInfo(path.name, match.group(2), created, path.stat().st_size)


def list_backups() -> list[BackupInfo]:
    found = [
        (path.stat().st_mtime, info)
        for path in backup_dir().iterdir()
        if path.is_file() and (info := _parse(path))
    ]
    # newest first; mtime breaks ties between backups made in the same second
    found.sort(key=lambda item: (item[1].created_at, item[0]), reverse=True)
    return [info for _, info in found]


def backup_path(name: str) -> Path:
    """Resolve a backup by name, refusing anything that is not one of ours."""
    if not BACKUP_RE.match(name):
        raise FileNotFoundError(name)
    path = backup_dir() / name
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def catalog_db_path() -> Path:
    return config.data_dir / "catalog" / CATALOG_DB


def _sqlite_copy(source: Path, dest: Path) -> None:
    """Consistent copy of a live database, WAL included (online backup API)."""
    src = sqlite3.connect(source, timeout=60)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _extra_files() -> list[Path]:
    files = []
    for path in config.data_dir.iterdir():
        if not path.is_file() or path.name.startswith(DB_NAME) or path.name.startswith(PENDING_RESTORE):
            continue
        if path.stat().st_size <= EXTRA_FILE_LIMIT:
            files.append(path)
    return files


def create_backup(kind: str = "manual") -> BackupInfo:
    """Snapshot the live database (plus API key / login files) into a zip."""
    if kind not in {"scheduled", "manual", "pre-restore"}:
        raise ValueError(kind)
    dest = _unique_dest(kind)
    with tempfile.TemporaryDirectory(dir=backup_dir()) as tmp:
        snapshot = Path(tmp) / DB_NAME
        src = sqlite3.connect(config.db_path, timeout=60)
        try:
            dst = sqlite3.connect(snapshot)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        partial = dest.with_suffix(".zip.partial")
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, DB_NAME)
            if catalog_db_path().is_file():
                catalog_copy = Path(tmp) / CATALOG_DB
                _sqlite_copy(catalog_db_path(), catalog_copy)
                archive.write(catalog_copy, CATALOG_DB)
            for extra in _extra_files():
                archive.write(extra, extra.name)
        partial.replace(dest)
    info = _parse(dest)
    assert info is not None
    log.info("database backup written: %s (%d bytes)", dest.name, info.size)
    return info


def prune_scheduled(keep: int) -> int:
    """Delete scheduled backups beyond the newest `keep`. Manual, uploaded
    and pre-restore backups are only ever deleted by the user."""
    scheduled = [info for info in list_backups() if info.kind == "scheduled"]
    removed = 0
    for info in scheduled[max(1, keep):]:
        (backup_dir() / info.name).unlink(missing_ok=True)
        removed += 1
    return removed


def latest_scheduled() -> BackupInfo | None:
    return next((info for info in list_backups() if info.kind == "scheduled"), None)


def delete_backup(name: str) -> None:
    backup_path(name).unlink()


# ---- validation / restore ------------------------------------------------

def _check_database(path: Path) -> None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise ValueError(f"backup database failed its integrity check: {result}")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"not a valid Mangarr database: {exc}") from exc
    finally:
        conn.close()
    missing = REQUIRED_TABLES - tables
    if missing:
        raise ValueError(f"not a Mangarr database (missing tables: {', '.join(sorted(missing))})")


def _check_entries(archive: zipfile.ZipFile, dest_dir: Path) -> list[str]:
    """Review M-05: refuse zips that are not shaped like our backups, and any
    that would not fit on the disk they are unpacked to."""
    infos = archive.infolist()
    names = [info.filename for info in infos]
    if len(names) > MAX_BACKUP_ENTRIES:
        raise ValueError(f"backup has {len(names)} entries; at most {MAX_BACKUP_ENTRIES} expected")
    if len(set(names)) != len(names):
        raise ValueError("backup has duplicate entries")
    if DB_NAME not in names:
        raise ValueError(f"the zip has no {DB_NAME}")
    for info in infos:
        name = info.filename
        if "/" in name or "\\" in name or name.startswith("."):
            raise ValueError(f"unexpected entry in backup: {name}")
        if name not in (DB_NAME, CATALOG_DB) and info.file_size > EXTRA_FILE_LIMIT:
            raise ValueError(f"unexpected large file in backup: {name}")
    needed = sum(info.file_size for info in infos)
    # leave some room: the live database keeps growing while this runs
    if needed + 64 * 1024 * 1024 > shutil.disk_usage(dest_dir).free:
        raise ValueError("not enough free disk space to unpack this backup")
    return names


def validate_backup(path: Path) -> None:
    """Raise ValueError unless `path` is a zip holding a healthy mangarr.db."""
    if not zipfile.is_zipfile(path):
        raise ValueError("not a zip file")
    with zipfile.ZipFile(path) as archive:
        _check_entries(archive, config.data_dir)
        with tempfile.TemporaryDirectory(dir=config.data_dir) as tmp:
            archive.extract(DB_NAME, tmp)
            _check_database(Path(tmp) / DB_NAME)


def store_upload(source: Path) -> BackupInfo:
    """Keep an uploaded backup (zip, or a bare mangarr.db) in the backup folder."""
    dest = _unique_dest("uploaded")
    if zipfile.is_zipfile(source):
        validate_backup(source)
        shutil.copyfile(source, dest)
    else:
        _check_database(source)
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(source, DB_NAME)
    info = _parse(dest)
    assert info is not None
    return info


def stage_restore(name: str) -> None:
    path = backup_path(name)
    validate_backup(path)
    staged = config.data_dir / (PENDING_RESTORE + ".partial")
    shutil.copyfile(path, staged)
    staged.replace(config.data_dir / PENDING_RESTORE)
    log.warning("restore of %s staged; it is applied when Mangarr restarts", name)


def apply_pending_restore() -> bool:
    """Called at startup before the database is opened."""
    pending = config.data_dir / PENDING_RESTORE
    if not pending.is_file():
        return False
    try:
        validate_backup(pending)
    except ValueError as exc:
        log.error("staged restore rejected, keeping the current database: %s", exc)
        pending.rename(pending.with_suffix(".rejected"))
        return False
    db_path = config.db_path
    # Review M-02: unpack and check everything next to the database first
    # (same filesystem, so the swap below is a rename), and only then touch
    # the live files. A failure before the swap leaves the current database
    # as it was; the staged zip stays until the swap is done, so a crash
    # retries on the next start.
    work = config.data_dir / ".restore-work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        with zipfile.ZipFile(pending) as archive:
            names = _check_entries(archive, config.data_dir)
            wanted = [n for n in names if n in (DB_NAME, CATALOG_DB) or n in RESTORABLE_EXTRAS]
            for name in names:
                if name not in wanted:
                    log.warning("restore: skipping unexpected file %s in the backup", name)
            for name in wanted:
                archive.extract(name, work)
        _check_database(work / DB_NAME)
        if CATALOG_DB in wanted:
            _check_catalog(work / CATALOG_DB)
        # come back paused so the restored state can be reviewed before any
        # download starts — written into the staged copy before it is swapped
        # in, so no crash can publish an unpaused restore (review M-02)
        conn = sqlite3.connect(work / DB_NAME)
        try:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('queue_paused', 'true')")
            conn.commit()
        finally:
            conn.close()
    except (ValueError, OSError, zipfile.BadZipFile, sqlite3.Error) as exc:
        shutil.rmtree(work, ignore_errors=True)
        log.error("staged restore could not be unpacked, keeping the current database: %s", exc)
        pending.rename(pending.with_suffix(".rejected"))
        return False
    if db_path.exists():
        # a copy of what is being replaced, in case the restore was a mistake
        create_backup("pre-restore")
        # fold the WAL into the old file, so no leftover WAL of the old
        # database can ever be replayed onto the restored one
        conn = sqlite3.connect(db_path, timeout=60)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    os.replace(work / DB_NAME, db_path)
    if CATALOG_DB in wanted:
        # a backup without catalog.db (older ones) leaves the catalog as it is
        _replace_sqlite(work / CATALOG_DB, catalog_db_path())
    for name in wanted:
        if name not in (DB_NAME, CATALOG_DB):
            os.replace(work / name, config.data_dir / name)
    shutil.rmtree(work, ignore_errors=True)
    pending.unlink()
    log.warning("database restored from backup; the queue is paused until resumed")
    return True


def _check_catalog(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise ValueError(f"backup catalog failed its integrity check: {result}")


def _replace_sqlite(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        conn = sqlite3.connect(dest, timeout=60)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{dest}{suffix}").unlink(missing_ok=True)
    shutil.move(str(source), str(dest))


def request_restart(delay: float = 1.0) -> None:
    """Exit after the response is sent; Docker's restart policy restarts us."""
    import threading

    def stop() -> None:
        log.warning("restarting Mangarr")
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Timer(delay, stop).start()


# ---- integrity / compaction / stats --------------------------------------

def file_sizes() -> dict[str, int]:
    db_path = config.db_path
    return {
        "database": db_path.stat().st_size if db_path.exists() else 0,
        "wal": Path(f"{db_path}-wal").stat().st_size if Path(f"{db_path}-wal").exists() else 0,
    }


def integrity_check() -> str:
    conn = sqlite3.connect(config.db_path, timeout=60)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    return "\n".join(str(row[0]) for row in rows[:50])


def vacuum() -> tuple[int, int]:
    """Rebuild the database file. Needs a moment of exclusive access, so the
    caller pauses the queue first. Returns (bytes before, bytes after)."""
    before = sum(file_sizes().values())
    conn = sqlite3.connect(config.db_path, timeout=120)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()
    after = sum(file_sizes().values())
    log.info("database compacted: %d -> %d bytes", before, after)
    return before, after


def table_counts() -> dict[str, int]:
    conn = sqlite3.connect(f"file:{config.db_path}?mode=ro", uri=True, timeout=60)
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in tables}
    finally:
        conn.close()


def cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)
