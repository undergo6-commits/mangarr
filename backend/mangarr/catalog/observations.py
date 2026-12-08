"""Recording what providers list, and proposing chapter rows from it.

Everything here is synchronous and runs in a worker thread through
CatalogStore.run(). Every write is idempotent: recording the same refresh
twice changes nothing but timestamps.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field

from .labels import label_from_number, normalize_label, same_number, sort_key, title_key
from .store import CatalogStore, utcnow

ALGORITHM_VERSION = 1
KEEP_OBSERVATIONS = 30  # per provider entry

COMPLETE, PARTIAL, CACHED, FAILED = "complete", "partial", "cached", "failed"


@dataclass
class SeriesRef:
    """What the operational side knows about a series. ``local_id`` only
    seeds a stable uuid for a series with no external IDs; it is not stored."""

    local_id: int
    catalog_uuid: str | None = None
    title: str = ""
    alt_titles: list[str] = field(default_factory=list)
    mangaupdates_id: int | None = None
    anilist_id: int | None = None
    mangabaka_id: int | None = None


@dataclass
class ReleaseObs:
    external_release_id: str
    parsed_number: float | None
    raw_label: str | None = None
    raw_name: str | None = None
    title: str = ""
    volume_label: str | None = None
    provider_order: int | None = None
    language: str = ""
    group_name: str = ""
    url: str = ""


@dataclass
class ProviderObs:
    provider_key: str
    external_series_id: str
    outcome: str  # complete | partial | cached | failed
    display_name: str = ""
    title: str = ""
    url: str = ""
    error: str = ""
    releases: list[ReleaseObs] = field(default_factory=list)


# --------------------------------------------------------------- identity

def ensure_series(conn: sqlite3.Connection, store: CatalogStore, ref: SeriesRef) -> str:
    """The catalog series for an operational series, created if needed.
    Same input, same answer: a retry after a failed link write finds the
    series created the first time."""
    now = utcnow()
    series_uuid = None
    if ref.catalog_uuid:
        series_uuid = store.resolve_uuid(conn, ref.catalog_uuid)
    if series_uuid is None:
        series_uuid = _find_by_external_ids(conn, ref)
    if series_uuid is None:
        namespace = uuid.UUID(conn.execute(
            "SELECT value FROM meta WHERE key='install_namespace'").fetchone()["value"])
        series_uuid = str(uuid.uuid5(namespace, f"series:{ref.local_id}"))
    conn.execute(
        "INSERT OR IGNORE INTO catalog_series (uuid, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (series_uuid, ref.title, now, now),
    )
    row = conn.execute(
        "SELECT title, identity_state FROM catalog_series WHERE uuid=?", (series_uuid,)
    ).fetchone()
    if row["identity_state"] != "manual" and ref.title and row["title"] != ref.title:
        conn.execute(
            "UPDATE catalog_series SET title=?, updated_at=?, revision=revision+1 WHERE uuid=?",
            (ref.title, now, series_uuid),
        )
    for namespace, value in (
        ("mangabaka", ref.mangabaka_id),
        ("mangaupdates", ref.mangaupdates_id),
        ("anilist", ref.anilist_id),
    ):
        if value:
            _set_auto_external_id(conn, series_uuid, namespace, str(value), now)
    for alias in [ref.title, *ref.alt_titles]:
        key = title_key(alias or "")
        if key:
            conn.execute(
                "INSERT OR IGNORE INTO catalog_aliases (series_uuid, alias, norm, source)"
                " VALUES (?, ?, ?, 'mangarr')",
                (series_uuid, alias.strip(), key),
            )
    return series_uuid


def _find_by_external_ids(conn: sqlite3.Connection, ref: SeriesRef) -> str | None:
    for namespace, value in (
        ("mangabaka", ref.mangabaka_id),
        ("mangaupdates", ref.mangaupdates_id),
        ("anilist", ref.anilist_id),
    ):
        if not value:
            continue
        rows = conn.execute(
            "SELECT DISTINCT series_uuid FROM catalog_external_ids"
            " WHERE namespace=? AND external_id=? AND verification != 'rejected'",
            (namespace, str(value)),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["series_uuid"]
        if len(rows) > 1:
            return None  # ambiguous: don't guess, keep this series separate
    return None


def _set_auto_external_id(conn, series_uuid: str, namespace: str, value: str, now: str) -> None:
    """Mangarr's current match for this namespace. Replaces an earlier
    automatic value (the user may have fixed the match); never touches a
    manual or rejected one."""
    manual = conn.execute(
        "SELECT 1 FROM catalog_external_ids WHERE series_uuid=? AND namespace=?"
        " AND verification IN ('manual', 'rejected') AND external_id=?",
        (series_uuid, namespace, value),
    ).fetchone()
    if manual:
        return
    conn.execute(
        "DELETE FROM catalog_external_ids WHERE series_uuid=? AND namespace=?"
        " AND verification='auto' AND external_id != ?",
        (series_uuid, namespace, value),
    )
    conn.execute(
        "INSERT INTO catalog_external_ids (series_uuid, namespace, external_id, verification,"
        " evidence, first_seen, last_verified) VALUES (?, ?, ?, 'auto', 'mangarr match', ?, ?)"
        " ON CONFLICT (series_uuid, namespace, external_id) DO UPDATE SET last_verified=excluded.last_verified",
        (series_uuid, namespace, value, now, now),
    )


# ------------------------------------------------------------ observations

def record(store: CatalogStore, ref: SeriesRef, observations: list[ProviderObs]) -> str:
    """Store one refresh's provider lists and re-propose chapter rows.
    Returns the catalog series uuid (for the operational link)."""
    with store.write() as conn:
        series_uuid = ensure_series(conn, store, ref)
        now = utcnow()
        for obs in observations:
            _record_one(conn, series_uuid, obs, now)
        propose(conn, series_uuid)
    return series_uuid


def _record_one(conn, series_uuid: str, obs: ProviderObs, now: str) -> None:
    conn.execute(
        "INSERT INTO catalog_providers (key, display_name, first_seen) VALUES (?, ?, ?)"
        " ON CONFLICT (key) DO UPDATE SET display_name=CASE WHEN excluded.display_name != ''"
        " THEN excluded.display_name ELSE display_name END",
        (obs.provider_key, obs.display_name, now),
    )
    conn.execute(
        "INSERT INTO catalog_provider_series (series_uuid, provider_key, external_series_id,"
        " title, url, last_attempt) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (series_uuid, provider_key, external_series_id) DO UPDATE SET"
        " last_attempt=excluded.last_attempt,"
        " title=CASE WHEN excluded.title != '' THEN excluded.title ELSE title END,"
        " url=CASE WHEN excluded.url != '' THEN excluded.url ELSE url END",
        (series_uuid, obs.provider_key, obs.external_series_id, obs.title, obs.url, now),
    )
    ps_id = conn.execute(
        "SELECT id FROM catalog_provider_series WHERE series_uuid=? AND provider_key=?"
        " AND external_series_id=?",
        (series_uuid, obs.provider_key, obs.external_series_id),
    ).fetchone()["id"]
    ok = obs.outcome in (COMPLETE, CACHED, PARTIAL)
    if ok:
        conn.execute("UPDATE catalog_provider_series SET last_success=? WHERE id=?", (now, ps_id))
        conn.execute("UPDATE catalog_providers SET last_success=? WHERE key=?", (now, obs.provider_key))
        seen: set[str] = set()
        for rel in obs.releases:
            if not rel.external_release_id or rel.external_release_id in seen:
                continue
            seen.add(rel.external_release_id)
            _upsert_release(conn, ps_id, rel, now)
        if obs.outcome in (COMPLETE, CACHED):
            # only a whole list can say a release is gone; a partial or
            # failed answer never erases what was seen before
            listed = conn.execute(
                "SELECT id, external_release_id FROM catalog_releases"
                " WHERE provider_series_id=? AND listed=1", (ps_id,)
            ).fetchall()
            gone = [r["id"] for r in listed if r["external_release_id"] not in seen]
            conn.executemany(
                "UPDATE catalog_releases SET listed=0, revision=revision+1 WHERE id=?",
                [(i,) for i in gone],
            )
    conn.execute(
        "INSERT INTO catalog_observations (provider_series_id, observed_at, outcome, release_count, error)"
        " VALUES (?, ?, ?, ?, ?)",
        (ps_id, now, obs.outcome, len(obs.releases) if ok else 0, (obs.error or "")[:500]),
    )
    conn.execute(
        "DELETE FROM catalog_observations WHERE provider_series_id=? AND id NOT IN ("
        " SELECT id FROM catalog_observations WHERE provider_series_id=?"
        " ORDER BY observed_at DESC, id DESC LIMIT ?)",
        (ps_id, ps_id, KEEP_OBSERVATIONS),
    )


_RELEASE_FIELDS = ("raw_label", "raw_name", "title", "volume_label", "parsed_number",
                   "provider_order", "language", "group_name", "url")


def _upsert_release(conn, ps_id: int, rel: ReleaseObs, now: str) -> None:
    values = {f: getattr(rel, f) for f in _RELEASE_FIELDS}
    row = conn.execute(
        "SELECT * FROM catalog_releases WHERE provider_series_id=? AND external_release_id=?",
        (ps_id, rel.external_release_id),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO catalog_releases (provider_series_id, external_release_id, "
            + ", ".join(_RELEASE_FIELDS) + ", first_seen, last_seen) VALUES (?, ?, "
            + ", ".join("?" for _ in _RELEASE_FIELDS) + ", ?, ?)",
            (ps_id, rel.external_release_id, *values.values(), now, now),
        )
        return
    changed = {k: v for k, v in values.items() if row[k] != v}
    # a provider that stops exposing a raw label doesn't erase the one it showed
    if "raw_label" in changed and changed["raw_label"] is None:
        changed.pop("raw_label")
    sets = ", ".join(f"{k}=?" for k in changed)
    if changed or not row["listed"]:
        conn.execute(
            f"UPDATE catalog_releases SET {sets + ', ' if sets else ''}listed=1, last_seen=?,"
            " revision=revision+1 WHERE id=?",
            (*changed.values(), now, row["id"]),
        )
    else:
        conn.execute("UPDATE catalog_releases SET last_seen=? WHERE id=?", (now, row["id"]))


# --------------------------------------------------------------- proposals

_KIND_PATTERNS = [
    ("prologue_epilogue", re.compile(r"\b(prologue|epilogue)\b", re.I)),
    ("non_story", re.compile(r"\b(notice|announcement|hiatus|delay|recap|preview|q\s*&\s*a)\b", re.I)),
    ("extra", re.compile(r"\b(extra|bonus|side\s*stor(y|ies)|special|omake|afterword|spin[- ]?off)\b", re.I)),
]


def classify(label: str, titles: list[str]) -> tuple[str, str]:
    """(kind, evidence). A decimal label alone never makes an extra."""
    for kind, pattern in _KIND_PATTERNS:
        for title in titles:
            if title and pattern.search(title):
                return kind, f"title: {title[:80]}"
    if re.fullmatch(r"\d+", label):
        return "main", "whole chapter number"
    return "unknown", ""


def release_label(row) -> tuple[str | None, bool]:
    """(label, from_raw). Raw text wins; otherwise the parsed number."""
    raw = normalize_label(row["raw_label"])
    if raw is not None:
        return raw, True
    return label_from_number(row["parsed_number"]), False


def propose(conn: sqlite3.Connection, series_uuid: str) -> dict:
    """Rebuild automatic chapter rows and mappings for a series from its
    listed releases. Manual decisions (confirmed or rejected, chapters or
    mappings) are never changed."""
    now = utcnow()
    releases = conn.execute(
        "SELECT r.*, ps.provider_key FROM catalog_releases r"
        " JOIN catalog_provider_series ps ON ps.id = r.provider_series_id"
        " WHERE ps.series_uuid=? AND r.listed=1",
        (series_uuid,),
    ).fetchall()
    manual_releases = {r["release_id"] for r in conn.execute(
        "SELECT m.release_id FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
        " WHERE c.series_uuid=? AND m.decided_by='manual'", (series_uuid,)
    )}

    labelled: list[tuple[sqlite3.Row, str | None, bool]] = [
        (r, *release_label(r)) for r in releases
    ]
    raw_labels = {label for _, label, from_raw in labelled if label and from_raw}
    wanted: dict[int, tuple[str, str]] = {}  # release id -> (label, method)
    unresolved: dict[int, str] = {}
    for row, label, from_raw in labelled:
        if row["id"] in manual_releases:
            continue
        if label is None:
            unresolved[row["id"]] = "no chapter number"
            continue
        if not from_raw:
            twins = sorted(r for r in raw_labels if r != label and same_number(r, label))
            if twins:
                unresolved[row["id"]] = (
                    f"number {label} could be {' or '.join([label, *twins])}: another source "
                    "writes these as different chapters"
                )
                continue
        wanted[row["id"]] = (label, "label-agreement" if from_raw else "number-agreement")

    # chapter rows (deterministic uuids: the same label is always the same row)
    titles_by_label: dict[str, list[str]] = {}
    for row, label, _ in labelled:
        if label and row["id"] in wanted:
            titles_by_label.setdefault(label, []).append(row["title"] or row["raw_name"] or "")
    chapter_uuid: dict[str, str] = {}
    for label, titles in titles_by_label.items():
        cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{label}"))
        chapter_uuid[label] = cid
        kind, kind_evidence = classify(label, titles)
        title = next((t for t in titles if t), "")
        existing = conn.execute("SELECT * FROM catalog_chapters WHERE uuid=?", (cid,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, title, kind,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, series_uuid, label, sort_key(label), title, kind, now, now),
            )
        elif existing["decided_by"] == "auto" and (existing["kind"], existing["title"]) != (kind, title):
            conn.execute(
                "UPDATE catalog_chapters SET kind=?, title=?, revision=revision+1, updated_at=?"
                " WHERE uuid=?", (kind, title, now, cid),
            )

    # agreement counts as evidence
    providers_per_label: dict[str, set[str]] = {}
    for row, label, _ in labelled:
        if row["id"] in wanted:
            providers_per_label.setdefault(wanted[row["id"]][0], set()).add(row["provider_key"])

    current = conn.execute(
        "SELECT m.* FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
        " WHERE c.series_uuid=? AND m.decided_by='auto'", (series_uuid,)
    ).fetchall()
    listed_ids = {r["id"] for r in releases}
    keep: set[tuple[int, str]] = set()
    for release_id, (label, method) in wanted.items():
        cid = chapter_uuid[label]
        keep.add((release_id, cid))
        evidence = json.dumps({
            "label": label,
            "providers_agreeing": sorted(providers_per_label.get(label, ())),
        }, sort_keys=True)
        conn.execute(
            "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, state, method,"
            " evidence, algorithm_version, created_at, updated_at)"
            " VALUES (?, ?, 'exact', 'proposed', ?, ?, ?, ?, ?)"
            " ON CONFLICT (release_id, chapter_uuid) DO UPDATE SET"
            " method=excluded.method, evidence=excluded.evidence,"
            " algorithm_version=excluded.algorithm_version,"
            " revision=CASE WHEN evidence != excluded.evidence OR method != excluded.method"
            "   THEN revision+1 ELSE revision END,"
            " updated_at=CASE WHEN evidence != excluded.evidence OR method != excluded.method"
            "   THEN excluded.updated_at ELSE updated_at END"
            " WHERE decided_by='auto'",
            (release_id, cid, method, evidence, ALGORITHM_VERSION, now, now),
        )
    # automatic mappings this run no longer supports: only for releases that
    # are still listed (a delisted release keeps its last mapping as history)
    stale = [m["id"] for m in current
             if m["release_id"] in listed_ids and (m["release_id"], m["chapter_uuid"]) not in keep]
    conn.executemany("DELETE FROM catalog_mappings WHERE id=?", [(i,) for i in stale])

    conn.execute(
        "DELETE FROM catalog_unresolved WHERE release_id IN (SELECT r.id FROM catalog_releases r"
        " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id WHERE ps.series_uuid=?)",
        (series_uuid,),
    )
    conn.executemany(
        "INSERT INTO catalog_unresolved (release_id, reason, updated_at) VALUES (?, ?, ?)",
        [(rid, reason, now) for rid, reason in unresolved.items()],
    )
    # automatic rows nothing points at any more
    conn.execute(
        "DELETE FROM catalog_chapters WHERE series_uuid=? AND decided_by='auto' AND state='proposed'"
        " AND NOT EXISTS (SELECT 1 FROM catalog_mappings m WHERE m.chapter_uuid=catalog_chapters.uuid)",
        (series_uuid,),
    )
    return {"chapters": len(chapter_uuid), "mapped": len(wanted), "unresolved": len(unresolved)}
