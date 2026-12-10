"""Local MangaBaka snapshot: staged import, separate lookup index, lookups.

MangaBaka publishes a nightly SQLite dump (https://mangabaka.org/developers/dumps):
one ``series`` table built with ``sqlite-utils insert --flatten``. Nested
objects become ``parent_child`` columns (``source_manga_updates_id``) and
lists stay JSON text (``titles``, ``publishers``, ``links_v2``). Observed on
the 2026-12-08 dump: 148 columns, ~3.4 GB extracted, ~390 MB compressed,
no indexes besides the primary key. None of that is a contract, so every
column is discovered with PRAGMA table_info and quoted (some contain
hyphens, e.g. ``secondary_titles_ja-ro``).

Files under <data_dir>/catalog/:
  mangabaka.sqlite             the dump as published, opened read-only, never edited
  mangabaka.index.sqlite       Mangarr's lookup index for it (external IDs, titles)
  *.previous.sqlite            the last working pair, kept for rollback
The snapshot and its index are published together; a reader only trusts an
index whose recorded snapshot size matches the snapshot beside it, and falls
back to the previous pair otherwise. Learned catalog data is never in either
file, so replacing them never touches mappings.

Data license: MangaBaka data is free for personal, non-commercial use with
credit to MangaBaka and the original providers. Each installation downloads
its own copy; Mangarr never redistributes it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .labels import title_key

log = logging.getLogger(__name__)

DUMP_URL = "https://api.mangabaka.org/v1/database/series.sqlite.tar.gz"
SNAPSHOT_NAME = "mangabaka.sqlite"
INDEX_NAME = "mangabaka.index.sqlite"
PREVIOUS_SNAPSHOT = "mangabaka.previous.sqlite"
PREVIOUS_INDEX = "mangabaka.index.previous.sqlite"
MANUAL_DIR = "manual"  # under staging/
INDEX_FORMAT = "2"
MAX_EXTRACTED_BYTES = 30 * 1024 ** 3
SPARE_BYTES = 1024 ** 3
BATCH = 5000

# MangaBaka source keys -> catalog namespaces
NAMESPACES = {
    "manga_updates": "mangaupdates",
    "anilist": "anilist",
    "my_anime_list": "myanimelist",
    "anime_planet": "animeplanet",
    "kitsu": "kitsu",
    "shikimori": "shikimori",
    "anime_news_network": "animenewsnetwork",
    "mangadex": "mangadex",
}
# columns record() returns (plus every source_*_id and secondary_titles*)
RECORD_COLUMNS = (
    "id", "title", "titles", "native_title", "romanized_title", "type", "year", "state",
    "status", "merged_with", "total_chapters", "final_chapter", "final_volume", "publishers",
    "original_language", "authors", "artists", "is_licensed", "links_v2",
    "published_start_date", "published_end_date", "last_updated_at",
)
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


class SnapshotError(RuntimeError):
    """The snapshot could not be imported; the previous one is untouched."""


def q(identifier: str) -> str:
    """Quote an SQLite identifier (column names may contain hyphens)."""
    return '"' + identifier.replace('"', '""') + '"'


def from_base36(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    text = str(value or "").strip().lower()
    if not text or any(c not in _B36 for c in text):
        return None
    number = 0
    for c in text:
        number = number * 36 + _B36.index(c)
    return number or None


def normalize_external_id(namespace: str, value) -> str | None:
    """Lookup form of an external ID. MangaUpdates IDs are base36 text in
    MangaBaka ("rlpe3ta") and integers in Mangarr: both become the integer's
    decimal text. Others (Anime-Planet slugs, numbers) stay text."""
    if value is None or value == "":
        return None
    if namespace == "mangaupdates":
        number = from_base36(value)
        return str(number) if number else None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def decode(value):
    """JSON-encoded TEXT decoded; malformed or plain text returned as is."""
    if isinstance(value, str) and value[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


# ------------------------------------------------------------------ columns

def table_columns(conn: sqlite3.Connection) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(series)")]


def source_columns(columns: list[str]) -> dict[str, str]:
    """namespace -> column holding that provider's ID."""
    out = {}
    for column in columns:
        match = re.fullmatch(r"source_(.+)_id", column)
        if match:
            key = match.group(1)
            out[NAMESPACES.get(key, key)] = column
    return out


def legacy_title_columns(columns: list[str]) -> list[str]:
    return sorted(c for c in columns if c == "secondary_titles" or c.startswith("secondary_titles_"))


@dataclass
class TitleEntry:
    title: str
    language: str = ""
    is_primary: bool = False
    traits: str = ""      # comma-separated (official, native, ...)
    origin: str = ""      # column it came from


def titles_of(row: dict, legacy_columns: list[str]) -> list[TitleEntry]:
    """Every name a record goes by: the structured ``titles`` array first,
    then title / native / romanized, then legacy secondary_titles*.
    Deduplicated by lookup key, keeping the first (richest) entry."""
    out: list[TitleEntry] = []
    structured = decode(row.get("titles"))
    if isinstance(structured, list):
        for item in structured:
            if isinstance(item, dict) and isinstance(item.get("title"), str):
                traits = item.get("traits") if isinstance(item.get("traits"), list) else []
                out.append(TitleEntry(
                    item["title"], str(item.get("language") or ""), bool(item.get("is_primary")),
                    ",".join(str(t) for t in traits), "titles"))
    for column in ("title", "native_title", "romanized_title"):
        value = row.get(column)
        if isinstance(value, str) and value.strip():
            out.append(TitleEntry(value, "", column == "title", "", column))
    for column in legacy_columns:
        language = column[len("secondary_titles_"):] if column.startswith("secondary_titles_") else ""
        for title in _plain_titles(decode(row.get(column))):
            out.append(TitleEntry(title, language, False, "", column))
    seen, unique = set(), []
    for entry in out:
        key = title_key(entry.title)
        if key and key not in seen:
            seen.add(key)
            entry.title = entry.title.strip()
            unique.append(entry)
    return unique


def _plain_titles(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        out = []
        for item in value:
            out += _plain_titles(item.get("title") if isinstance(item, dict) else item)
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out += _plain_titles(item)
        return out
    return []


def merged_target(value) -> int | None:
    """merged_with's surviving ID. Its non-null form hasn't been seen yet, so
    accept an integer, digit text, or JSON holding an id."""
    value = decode(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    if isinstance(value, dict):
        return merged_target(value.get("id"))
    if isinstance(value, list) and len(value) == 1:
        return merged_target(value[0])
    return None


# ------------------------------------------------------------------ inspect

def inspect(path: Path) -> dict:
    """A schema report for a MangaBaka SQLite file (read-only)."""
    conn = _open_ro(path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        report: dict = {"file": str(path), "size_bytes": path.stat().st_size, "tables": tables}
        if "series" not in tables:
            return report
        columns = table_columns(conn)
        report["series_column_count"] = len(columns)
        report["series_columns"] = columns
        report["series_rows"] = conn.execute("SELECT COUNT(*) FROM series").fetchone()[0]
        report["source_columns"] = source_columns(columns)
        report["legacy_title_columns"] = legacy_title_columns(columns)
        for column in ("state", "type"):
            if column in columns:
                report[f"{column}s"] = {str(r[0]): r[1] for r in conn.execute(
                    f"SELECT {q(column)}, COUNT(*) FROM series GROUP BY 1 ORDER BY 2 DESC LIMIT 30")}
        if "merged_with" in columns:
            report["merged_with_samples"] = [r[0] for r in conn.execute(
                "SELECT merged_with FROM series WHERE merged_with IS NOT NULL LIMIT 5")]
        return report
    finally:
        conn.close()


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ------------------------------------------------------------- build index

@dataclass
class Prepared:
    series_rows: int
    external_ids: int
    aliases: int
    namespaces: list[str]
    seconds: float


def build_index(snapshot: Path, index: Path, *, source: str = "", sha1: str = "") -> Prepared:
    """Validate a staged snapshot (read-only) and build its lookup index in
    a separate file. Raises SnapshotError when the snapshot is unusable."""
    started = time.monotonic()
    index.unlink(missing_ok=True)
    try:
        snap = _open_ro(snapshot)
    except sqlite3.DatabaseError as exc:
        raise SnapshotError(f"not a usable SQLite file: {exc}") from None
    out = sqlite3.connect(index, isolation_level=None)
    try:
        check = snap.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise SnapshotError(f"SQLite check failed: {check}")
        tables = {r[0] for r in snap.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "series" not in tables:
            raise SnapshotError("no 'series' table: the dump format changed")
        columns = table_columns(snap)
        if "id" not in columns or "title" not in columns:
            raise SnapshotError("the series table has no id/title columns")
        sources = source_columns(columns)
        if "mangaupdates" not in sources:
            raise SnapshotError(
                f"no MangaUpdates ID column (expected source_manga_updates_id); found {sorted(sources)}")
        legacy = legacy_title_columns(columns)
        wanted = ["id", *sources.values()] + [
            c for c in ("titles", "title", "native_title", "romanized_title", "state", "merged_with")
            if c in columns] + legacy

        out.execute("PRAGMA journal_mode=OFF")  # a staged file: rebuilt from scratch on failure
        out.execute("PRAGMA synchronous=OFF")
        out.execute("BEGIN")
        out.execute("CREATE TABLE external_ids (namespace TEXT NOT NULL, external_id TEXT NOT NULL,"
                    " raw_id TEXT NOT NULL, series_id INTEGER NOT NULL)")
        out.execute("CREATE TABLE aliases (norm TEXT NOT NULL, series_id INTEGER NOT NULL,"
                    " title TEXT NOT NULL, language TEXT NOT NULL, is_primary INTEGER NOT NULL,"
                    " traits TEXT NOT NULL, origin TEXT NOT NULL)")
        out.execute("CREATE TABLE series_state (series_id INTEGER PRIMARY KEY, state TEXT,"
                    " merged_with INTEGER)")
        out.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

        rows = ids = aliases = 0
        cursor = snap.execute("SELECT " + ", ".join(q(c) for c in dict.fromkeys(wanted)) + " FROM series")
        while batch := cursor.fetchmany(BATCH):
            id_rows, alias_rows, state_rows = [], [], []
            for raw in batch:
                row = dict(raw)
                sid = row["id"]
                if not isinstance(sid, int):
                    continue
                rows += 1
                for namespace, column in sources.items():
                    value = normalize_external_id(namespace, row.get(column))
                    if value:
                        id_rows.append((namespace, value, str(row[column]), sid))
                for entry in titles_of(row, legacy):
                    alias_rows.append((title_key(entry.title), sid, entry.title[:300], entry.language,
                                       int(entry.is_primary), entry.traits, entry.origin))
                state_rows.append((sid, row.get("state"), merged_target(row.get("merged_with"))))
            out.executemany("INSERT INTO external_ids VALUES (?, ?, ?, ?)", id_rows)
            out.executemany("INSERT INTO aliases VALUES (?, ?, ?, ?, ?, ?, ?)", alias_rows)
            out.executemany("INSERT INTO series_state VALUES (?, ?, ?)", state_rows)
            ids += len(id_rows)
            aliases += len(alias_rows)
        if rows == 0:
            raise SnapshotError("the series table is empty")
        out.execute("CREATE INDEX ix_external_ids ON external_ids (namespace, external_id)")
        out.execute("CREATE INDEX ix_aliases ON aliases (norm)")
        meta = {
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "snapshot_size": str(snapshot.stat().st_size),
            "source": source,
            "sha1": sha1,
            "series_rows": str(rows),
            "column_count": str(len(columns)),
            "namespaces": ",".join(sorted(sources)),
            "format": INDEX_FORMAT,
        }
        out.executemany("INSERT INTO meta VALUES (?, ?)", list(meta.items()))
        out.execute("COMMIT")
    except sqlite3.DatabaseError as exc:
        raise SnapshotError(f"snapshot could not be read: {exc}") from None
    finally:
        snap.close()
        out.close()

    # a lookup must work before this pair may replace anything
    reader = SnapshotReader(snapshot, index)
    probe = _probe_id(index)
    # stored as decimal text; Mangarr asks with the integer
    found = reader.ids_for("mangaupdates", int(probe)) if probe else []
    if not found:
        raise SnapshotError("lookup by MangaUpdates ID returned nothing")
    if reader.record(found[0], follow_merges=False) is None:
        raise SnapshotError("record lookup returned nothing")
    return Prepared(rows, ids, aliases, sorted(sources), round(time.monotonic() - started, 1))


def _probe_id(index: Path) -> str | None:
    conn = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT external_id FROM external_ids WHERE namespace='mangaupdates' LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# ------------------------------------------------------------------ reading

class SnapshotReader:
    """Lookups in a published snapshot + index pair, both opened read-only
    per call, so a pair replaced in between is picked up by the next call."""

    def __init__(self, snapshot: Path, index: Path,
                 previous: tuple[Path, Path] | None = None) -> None:
        self.pairs = [(Path(snapshot), Path(index))]
        if previous is not None:
            self.pairs.append((Path(previous[0]), Path(previous[1])))

    def _pair(self) -> tuple[Path, Path] | None:
        for snapshot, index in self.pairs:
            if snapshot.exists() and index.exists() and _index_matches(snapshot, index):
                return snapshot, index
        return None

    def available(self) -> bool:
        return self._pair() is not None

    def _paths(self) -> tuple[Path, Path]:
        pair = self._pair()
        if pair is None:
            raise SnapshotError("no MangaBaka snapshot imported")
        return pair

    def meta(self) -> dict:
        _, index = self._paths()
        conn = _open_ro(index)
        try:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()

    def ids_for(self, namespace: str, external_id) -> list[int]:
        value = normalize_external_id(namespace, external_id)
        if not value:
            return []
        _, index = self._paths()
        conn = _open_ro(index)
        try:
            return sorted({r[0] for r in conn.execute(
                "SELECT series_id FROM external_ids WHERE namespace=? AND external_id=?",
                (namespace, value))})
        finally:
            conn.close()

    def search_title(self, title: str, limit: int = 20) -> list[dict]:
        """Every record with this exact name (after normalization). Several
        unrelated series can share one: all are returned."""
        key = title_key(title)
        if not key:
            return []
        _, index = self._paths()
        conn = _open_ro(index)
        try:
            return [dict(r) for r in conn.execute(
                "SELECT series_id, title, language, is_primary, traits, origin FROM aliases"
                " WHERE norm=? ORDER BY is_primary DESC LIMIT ?", (key, limit))]
        finally:
            conn.close()

    def record(self, series_id: int, *, follow_merges: bool = True) -> dict | None:
        """The active record in the API's shape (what catalog_identity
        reads), following merges. Selects named columns only."""
        snapshot, _ = self._paths()
        conn = _open_ro(snapshot)
        try:
            columns = table_columns(conn)
            legacy = legacy_title_columns(columns)
            wanted = [c for c in RECORD_COLUMNS if c in columns]
            wanted += list(source_columns(columns).values()) + legacy
            select = "SELECT " + ", ".join(q(c) for c in dict.fromkeys(wanted)) + " FROM series WHERE id=?"
            seen: set[int] = set()
            current = series_id
            for _ in range(5):
                if current in seen:
                    return None
                seen.add(current)
                row = conn.execute(select, (current,)).fetchone()
                if row is None:
                    return None
                record = to_record(dict(row), legacy)
                if not follow_merges:
                    return record
                target = merged_target(record.get("merged_with"))
                if record.get("state") == "merged" and target:
                    current = target
                    continue
                return record if record.get("state") in ("active", None) else None
            return None
        finally:
            conn.close()


def _index_matches(snapshot: Path, index: Path) -> bool:
    try:
        conn = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='snapshot_size'").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False
    return row is not None and row[0] == str(snapshot.stat().st_size)


def to_record(row: dict, legacy_columns: list[str]) -> dict:
    """API-shaped record from selected flattened columns: source IDs under
    ``source``, legacy titles under ``secondary_titles``, JSON decoded."""
    out: dict = {"source": {}, "secondary_titles": {}}
    for key, value in row.items():
        value = decode(value)
        match = re.fullmatch(r"source_(.+)_id", key)
        if match:
            out["source"].setdefault(match.group(1), {})["id"] = value
        elif key in legacy_columns:
            language = key[len("secondary_titles_"):] if key != "secondary_titles" else "_"
            if value:
                out["secondary_titles"][language] = value
        else:
            out[key] = value
    # structured titles count as secondary titles for record_titles()
    if isinstance(out.get("titles"), list):
        out["secondary_titles"]["titles"] = [
            t for t in out["titles"] if isinstance(t, dict) and t.get("title")]
    return out


# ------------------------------------------------------------------- import

_progress: dict = {"running": False, "step": "", "error": "", "done_bytes": 0, "total_bytes": 0}


def progress() -> dict:
    return dict(_progress)


def _step(name: str) -> None:
    _progress["step"] = name
    log.info("MangaBaka import: %s", name)


def extract_single_sqlite(archive: Path, dest: Path, max_bytes: int = MAX_EXTRACTED_BYTES) -> int:
    """Extract the one SQLite file from a .tar.gz, refusing anything else
    (links, devices, several files, oversized members). Member paths are
    never used: the file is written to ``dest``."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = [m for m in tar.getmembers() if not m.isdir()]
            files = [m for m in members if m.isfile()]
            if len(members) != len(files):
                raise SnapshotError("the archive contains links or special files")
            candidates = [m for m in files if m.name.lower().endswith((".sqlite", ".db", ".sqlite3"))]
            if len(candidates) != 1:
                raise SnapshotError(f"expected one SQLite file in the archive, found {len(candidates)}")
            member = candidates[0]
            if member.size > max_bytes:
                raise SnapshotError(f"archive member is too large ({member.size} bytes)")
            source = tar.extractfile(member)
            if source is None:
                raise SnapshotError("archive member cannot be read")
            with source, open(dest, "wb") as out:
                return _copy_capped(source, out, max_bytes)
    except (tarfile.TarError, EOFError) as exc:
        raise SnapshotError(f"archive could not be read: {exc}") from None


def decompress_zst(archive: Path, dest: Path, max_bytes: int = MAX_EXTRACTED_BYTES) -> int:
    """.zst via the zstandard module or the zstd program, whichever exists."""
    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError:
        zstandard = None
    if zstandard is not None:
        with open(archive, "rb") as raw, open(dest, "wb") as out:
            with zstandard.ZstdDecompressor().stream_reader(raw) as reader:
                return _copy_capped(reader, out, max_bytes)
    if shutil.which("zstd"):
        with open(dest, "wb") as out:
            proc = subprocess.Popen(["zstd", "-dc", "--", str(archive)], stdout=subprocess.PIPE)
            try:
                written = _copy_capped(proc.stdout, out, max_bytes)
            except BaseException:
                proc.kill()
                raise
            finally:
                proc.stdout.close()
            if proc.wait() != 0:
                raise SnapshotError("zstd could not decompress the file")
            return written
    raise SnapshotError(
        "this image cannot read .zst files: use series.sqlite.tar.gz, or decompress first "
        "(zstd -d series.sqlite.zst) and import series.sqlite")


def _copy_capped(source, out, max_bytes: int) -> int:
    written = 0
    while chunk := source.read(1024 * 1024):
        written += len(chunk)
        if written > max_bytes:
            raise SnapshotError("extracted file exceeds the size limit")
        out.write(chunk)
    out.flush()
    os.fsync(out.fileno())
    return written


def sha1_of(path: Path) -> str:
    digest = hashlib.sha1()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha1(text: str) -> str | None:
    match = re.search(r"\b([0-9a-fA-F]{40})\b", text or "")
    return match.group(1).lower() if match else None


def publish(staged_snapshot: Path, staged_index: Path, catalog_dir: Path) -> None:
    """Current pair -> previous, staged pair -> current. A reader that finds
    the current pair half-replaced falls back to the previous pair."""
    for name, previous in ((SNAPSHOT_NAME, PREVIOUS_SNAPSHOT), (INDEX_NAME, PREVIOUS_INDEX)):
        current = catalog_dir / name
        if current.exists():
            os.replace(current, catalog_dir / previous)
    os.replace(staged_index, catalog_dir / INDEX_NAME)
    os.replace(staged_snapshot, catalog_dir / SNAPSHOT_NAME)


def check_space(folder: Path, need_bytes: int) -> None:
    free = shutil.disk_usage(folder).free
    need = need_bytes + SPARE_BYTES
    if free < need:
        raise SnapshotError(
            f"not enough free space in {folder}: {free // 1024 ** 2} MiB free, "
            f"about {need // 1024 ** 2} MiB needed")


def _place(source: Path, dest: Path) -> None:
    """A hard link when possible (instant, no extra space), else a copy.
    The source file is left where it is."""
    dest.unlink(missing_ok=True)
    try:
        os.link(source, dest)
    except OSError:
        check_space(dest.parent, source.stat().st_size)
        shutil.copyfile(source, dest)


def stage_and_publish(archive: Path, catalog_dir: Path, *, expected_sha1: str | None,
                      source: str) -> Prepared:
    """Checksum, extract, validate, index, publish. Runs in a worker thread.
    Any failure leaves the published pair exactly as it was."""
    staging = catalog_dir / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    staged = staging / "mangabaka.staged.sqlite"
    staged_index = staging / "mangabaka.index.staged.sqlite"
    if expected_sha1:
        _step("checking the checksum")
        actual = sha1_of(archive)
        if actual != expected_sha1:
            raise SnapshotError(f"checksum mismatch (expected {expected_sha1}, got {actual})")
    try:
        name = archive.name.lower()
        _step("extracting")
        if name.endswith((".sqlite", ".db", ".sqlite3")):
            _place(archive, staged)
        else:
            check_space(catalog_dir, archive.stat().st_size * 12)
            if name.endswith(".zst"):
                decompress_zst(archive, staged)
            else:
                extract_single_sqlite(archive, staged)
        _step("validating and indexing")
        prepared = build_index(staged, staged_index, source=source, sha1=expected_sha1 or "")
        _step("publishing")
        publish(staged, staged_index, catalog_dir)
        return prepared
    finally:
        staged.unlink(missing_ok=True)
        staged_index.unlink(missing_ok=True)


def _fail(exc: BaseException) -> dict:
    _progress["error"] = str(exc) if isinstance(exc, SnapshotError) else f"{type(exc).__name__}: {exc}"
    _step("failed")
    log.warning("MangaBaka import failed: %s (previous snapshot kept)", _progress["error"])
    return progress()


async def download_and_import(catalog_dir: Path, *, url: str = DUMP_URL, client=None) -> dict:
    """Download the dump, verify, validate and publish it. The current
    snapshot keeps working until the new one has passed every check."""
    import httpx

    if _progress["running"]:
        return progress()
    _progress.update(running=True, step="starting", error="", done_bytes=0, total_bytes=0)
    staging = catalog_dir / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    archive = staging / url.rsplit("/", 1)[-1]
    own = client is None
    client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(60, read=300), follow_redirects=True,
        headers={"User-Agent": "Mangarr (+https://github.com/undergo6-commits/mangarr)"})
    try:
        _step("checking free space")
        try:
            head = await client.head(url)
            length = int(head.headers.get("content-length") or 0)
        except (httpx.HTTPError, ValueError):
            length = 0
        await asyncio.to_thread(check_space, catalog_dir, (length or 450 * 1024 ** 2) * 13)
        _progress["total_bytes"] = length

        _step("downloading the checksum")
        expected = None
        try:
            resp = await client.get(url + ".sha1")
            if resp.status_code == 200:
                expected = parse_sha1(resp.text)
        except httpx.HTTPError:
            pass
        if expected is None:
            raise SnapshotError("the published checksum could not be read")

        _step("downloading")
        archive.unlink(missing_ok=True)
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise SnapshotError(f"download failed: HTTP {resp.status_code}")
            with open(archive, "wb") as out:
                async for chunk in resp.aiter_bytes(1024 * 1024):
                    out.write(chunk)
                    _progress["done_bytes"] += len(chunk)
        prepared = await asyncio.to_thread(
            stage_and_publish, archive, catalog_dir, expected_sha1=expected, source=url)
        _step("done")
        return {**progress(), "result": asdict(prepared)}
    except Exception as exc:  # noqa: BLE001 — reported; the app and the old snapshot carry on
        return _fail(exc)
    finally:
        archive.unlink(missing_ok=True)
        _progress["running"] = False
        if own:
            await client.aclose()


def manual_folder(catalog_dir: Path) -> Path:
    return catalog_dir / "staging" / MANUAL_DIR


async def import_manual(catalog_dir: Path) -> dict:
    """Import a dump placed in <catalog>/staging/manual/: series.sqlite
    (hard-linked, not copied, when on the same filesystem), series.sqlite.zst
    or series.sqlite.tar.gz, with a matching .sha1 beside it if you have one.
    The file you placed is left in place."""
    if _progress["running"]:
        return progress()
    folder = manual_folder(catalog_dir)
    folder.mkdir(parents=True, exist_ok=True)
    _progress.update(running=True, step="starting", error="", done_bytes=0, total_bytes=0)
    try:
        candidates = sorted(p for p in folder.iterdir() if p.is_file() and p.name.lower().endswith(
            (".sqlite", ".db", ".sqlite3", ".zst", ".tar.gz")))
        if len(candidates) != 1:
            raise SnapshotError(
                f"put exactly one series.sqlite, series.sqlite.zst or series.sqlite.tar.gz in "
                f"{folder} (found {len(candidates)})")
        archive = candidates[0]
        sha_file = archive.with_name(archive.name + ".sha1")
        expected = parse_sha1(sha_file.read_text()) if sha_file.exists() else None
        prepared = await asyncio.to_thread(
            stage_and_publish, archive, catalog_dir,
            expected_sha1=expected, source=f"manual:{archive.name}")
        _step("done")
        return {**progress(), "result": asdict(prepared), "checksum_verified": bool(expected)}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)
    finally:
        _progress["running"] = False
