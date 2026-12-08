"""Manual decisions: reviewing proposals in bulk, mapping single releases,
and identity corrections. Every decision is logged, can be revoked, and is
never changed by automation (reconcile.propose skips decided releases)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict

from .labels import normalize_label, sort_key
from .observations import SeriesRef, ensure_series
from .reconcile import propose
from .store import CatalogStore, utcnow

RELATIONS = ("exact", "offset", "split_part", "combined", "partial", "extra")
NAMESPACES = ("mangaupdates", "anilist", "mangabaka", "myanimelist", "kitsu", "animeplanet")


class ReviewError(ValueError):
    """The decision can't be applied as asked (shown to the user)."""


def _family(method: str) -> str:
    if method.startswith("offset:"):
        return method
    if method.startswith("split"):
        return "split"
    return method


_DESCRIBE = {
    "label-agreement": "chapters numbered the same as other sources",
    "number-agreement": "chapters matched by number",
    "split": "chapters released in parts",
    "combined-range": "releases covering several chapters",
}


def _describe(family: str) -> str:
    if family.startswith("offset:"):
        _, delta, rng = family.split(":", 2)
        n = int(delta)
        return (f"numbered {abs(n)} {'higher' if n > 0 else 'lower'} than the other sources "
                f"(its chapters {rng})")
    return _DESCRIBE.get(family, family)


def _log(conn, series_uuid: str, entity_type: str, entity_id, action: str,
         before=None, after=None, reason: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO catalog_decisions (series_uuid, entity_type, entity_id, action, before, after,"
        " decided_by, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, 'user', ?, ?)",
        (series_uuid, entity_type, str(entity_id), action, json.dumps(before or {}, sort_keys=True),
         json.dumps(after or {}, sort_keys=True), reason[:500], utcnow()))
    return cur.lastrowid


# ---------------------------------------------------------------- patterns

def patterns(store: CatalogStore, series_uuid: str) -> list[dict]:
    """Open automatic proposals grouped by source and kind, so a consistent
    numbering pattern is accepted or rejected once instead of per chapter."""
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT m.id, m.method, m.part_index, c.label, r.raw_label, r.raw_name, r.title,"
            " ps.id AS ps_id, ps.provider_key, p.display_name"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " JOIN catalog_providers p ON p.key=ps.provider_key"
            " WHERE c.series_uuid=? AND ps.active=1 AND r.listed=1 AND m.decided_by='auto'"
            " AND m.state='proposed'", (series_uuid,)).fetchall()
    groups: dict[tuple[int, str], list] = defaultdict(list)
    for row in rows:
        groups[(row["ps_id"], _family(row["method"]))].append(row)
    out = []
    for (ps_id, family), items in groups.items():
        items.sort(key=lambda r: (sort_key(r["label"]), r["part_index"] or 0))
        first = items[0]
        out.append({
            "key": f"{ps_id}|{family}",
            "provider_series_id": ps_id,
            "provider": first["provider_key"],
            "name": first["display_name"] or first["provider_key"],
            "kind": "offset" if family.startswith("offset:") else family,
            "description": _describe(family),
            "count": len(items),
            "examples": [{
                "source": r["raw_label"] or r["raw_name"] or r["title"] or "?",
                "chapter": r["label"] + (f" part {r['part_index']}" if r["part_index"] else ""),
            } for r in items[:4]],
        })
    order = {"offset": 0, "split": 1, "combined-range": 2, "number-agreement": 3, "label-agreement": 4}
    out.sort(key=lambda p: (order.get(p["kind"], 9), p["name"]))
    return out


def decide_pattern(store: CatalogStore, series_uuid: str, key: str, accept: bool,
                   expected_count: int | None = None) -> dict:
    try:
        ps_text, family = key.split("|", 1)
        ps_id = int(ps_text)
    except ValueError:
        raise ReviewError("unknown pattern") from None
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = [r for r in conn.execute(
            "SELECT m.id, m.method, m.release_id, c.label, m.part_index FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE c.series_uuid=? AND r.provider_series_id=? AND r.listed=1"
            " AND m.decided_by='auto' AND m.state='proposed'", (series_uuid, ps_id)).fetchall()
            if _family(r["method"]) == family]
        if not rows:
            raise ReviewError("nothing left to decide for this pattern (it may have changed)")
        if expected_count is not None and expected_count != len(rows):
            raise ReviewError("the proposals changed since you looked; reload and review again")
        state = "confirmed" if accept else "rejected"
        now = utcnow()
        conn.executemany(
            "UPDATE catalog_mappings SET state=?, decided_by='manual', revision=revision+1,"
            " updated_at=? WHERE id=?", [(state, now, r["id"]) for r in rows])
        _log(conn, series_uuid, "pattern", key, "accept" if accept else "reject",
             after={"mappings": [r["id"] for r in rows], "count": len(rows), "family": family})
        propose(conn, series_uuid)
    return {"decided": len(rows), "state": state}


# ----------------------------------------------------------------- releases

def _series_of_release(conn, release_id: int) -> str:
    row = conn.execute(
        "SELECT ps.series_uuid FROM catalog_releases r JOIN catalog_provider_series ps"
        " ON ps.id=r.provider_series_id WHERE r.id=?", (release_id,)).fetchone()
    if row is None:
        raise ReviewError("release not found")
    return row["series_uuid"]


def _mappings_of(conn, release_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT m.id, c.label, m.relation, m.part_index, m.state, m.decided_by FROM catalog_mappings m"
        " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid WHERE m.release_id=?", (release_id,))]


def map_release(store: CatalogStore, release_id: int, targets: list[dict], reason: str = "") -> dict:
    """Say which chapter(s) a release is. ``targets``: [{"label": "3",
    "part": 1 | None, "relation": "split_part"}] (several for a combined
    release). Replaces whatever the release was mapped to."""
    if not targets or len(targets) > 20:
        raise ReviewError("give between 1 and 20 chapters")
    clean = []
    for t in targets:
        label = normalize_label(str(t.get("label", "")).strip())
        if label is None:
            raise ReviewError(f"{t.get('label')!r} is not a chapter number")
        relation = t.get("relation") or ("split_part" if t.get("part") else "exact")
        if relation not in RELATIONS:
            raise ReviewError(f"relation must be one of {', '.join(RELATIONS)}")
        part = t.get("part")
        if part is not None and (not isinstance(part, int) or not 1 <= part <= 20):
            raise ReviewError("part must be a number from 1 to 20")
        if relation == "split_part" and part is None:
            raise ReviewError("a part needs its part number")
        clean.append((label, relation, part))
    if len(clean) > 1 and any(rel != "combined" for _, rel, _ in clean):
        raise ReviewError("several chapters for one release must all be 'combined'")
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = _mappings_of(conn, release_id)
        conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (release_id,))
        now = utcnow()
        for label, relation, part in clean:
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{label}"))
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, state, decided_by,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, ?)"
                " ON CONFLICT (uuid) DO UPDATE SET state=CASE WHEN state='rejected' THEN 'confirmed'"
                " ELSE state END", (cid, series_uuid, label, sort_key(label), now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, part_index, state,"
                " method, evidence, decided_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, 'manual', ?, ?)",
                (release_id, cid, relation, part, json.dumps({"reason": reason[:200]}), now, now))
        _log(conn, series_uuid, "release", release_id, "map", before={"mappings": before},
             after={"targets": [{"label": l, "relation": r, "part": p} for l, r, p in clean]},
             reason=reason)
        propose(conn, series_uuid)
    return {"release_id": release_id, "mapped": len(clean)}


def reject_release(store: CatalogStore, release_id: int, reason: str = "") -> dict:
    """"This release is not any chapter of this series" (or not one we can
    place): keeps automation from proposing it again."""
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = _mappings_of(conn, release_id)
        now = utcnow()
        if before:
            conn.execute("UPDATE catalog_mappings SET state='rejected', decided_by='manual',"
                         " revision=revision+1, updated_at=? WHERE release_id=?", (now, release_id))
        else:
            # nothing proposed for it: hold the rejection on a placeholder row
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), "chapter:__rejected__"))
            conn.execute(
                "INSERT OR IGNORE INTO catalog_chapters (uuid, series_uuid, label, sort_key, state,"
                " decided_by, created_at, updated_at) VALUES (?, ?, '__rejected__', 1e18, 'rejected',"
                " 'manual', ?, ?)", (cid, series_uuid, now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, state, method, decided_by,"
                " created_at, updated_at) VALUES (?, ?, 'rejected', 'manual', 'manual', ?, ?)",
                (release_id, cid, now, now))
        _log(conn, series_uuid, "release", release_id, "reject", before={"mappings": before}, reason=reason)
        propose(conn, series_uuid)
    return {"release_id": release_id, "rejected": True}


def clear_release(store: CatalogStore, release_id: int) -> dict:
    """Withdraw your decision for a release: automation proposes again."""
    with store.write() as conn:
        series_uuid = _series_of_release(conn, release_id)
        before = [m for m in _mappings_of(conn, release_id) if m["decided_by"] == "manual"]
        if not before:
            raise ReviewError("this release has no decision of yours")
        conn.execute("DELETE FROM catalog_mappings WHERE release_id=? AND decided_by='manual'", (release_id,))
        now = utcnow()
        conn.execute("UPDATE catalog_decisions SET revoked_at=? WHERE entity_type='release' AND entity_id=?"
                     " AND revoked_at IS NULL", (now, str(release_id)))
        _log(conn, series_uuid, "release", release_id, "clear", before={"mappings": before})
        propose(conn, series_uuid)
    return {"release_id": release_id, "cleared": len(before)}


def history(store: CatalogStore, series_uuid: str, limit: int = 50) -> list[dict]:
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        return [dict(r) for r in conn.execute(
            "SELECT id, entity_type, entity_id, action, before, after, reason, created_at, revoked_at"
            " FROM catalog_decisions WHERE series_uuid=? ORDER BY id DESC LIMIT ?", (series_uuid, limit))]


def rejected_releases(conn: sqlite3.Connection, series_uuid: str) -> list[dict]:
    """Listed releases you rejected (shown so the decision can be undone)."""
    return [dict(r) for r in conn.execute(
        "SELECT DISTINCT r.id AS release_id, r.raw_label, r.raw_name, r.title, r.parsed_number,"
        " r.group_name, ps.provider_key FROM catalog_mappings m"
        " JOIN catalog_releases r ON r.id=m.release_id"
        " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
        " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1 AND m.decided_by='manual'"
        " AND m.state='rejected' AND NOT EXISTS (SELECT 1 FROM catalog_mappings x"
        "   WHERE x.release_id=r.id AND x.state != 'rejected')", (series_uuid,))]


# ----------------------------------------------------------------- identity

def record_identity(store: CatalogStore, ref: SeriesRef, namespace: str, value: str,
                    *, replaced: dict[str, object] | None = None, action: str = "fix-match") -> str:
    """A hand-picked or hand-confirmed entry: the ID becomes a manual fact
    for this series, and every ID it replaced (``replaced``: namespace ->
    old value) is recorded as rejected for it. Returns the catalog series
    uuid (for the link)."""
    if namespace not in NAMESPACES:
        raise ReviewError(f"unknown namespace {namespace}")
    value = str(value).strip()
    if not value:
        raise ReviewError("empty ID")
    replaced = {ns: str(v) for ns, v in (replaced or {}).items()
                if v not in (None, "") and ns in NAMESPACES and not (ns == namespace and str(v) == value)}
    with store.write() as conn:
        series_uuid = ensure_series(conn, store, ref)
        now = utcnow()
        upsert = (
            "INSERT INTO catalog_external_ids (series_uuid, namespace, external_id, verification,"
            " evidence, first_seen, last_verified) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (series_uuid, namespace, external_id) DO UPDATE SET"
            " verification=excluded.verification, evidence=excluded.evidence,"
            " last_verified=excluded.last_verified")
        conn.execute(upsert, (series_uuid, namespace, value, "manual", f"user: {action}", now, now))
        for ns, old in replaced.items():
            conn.execute(upsert, (series_uuid, ns, old, "rejected",
                                  f"user: replaced by {namespace} {value}", now, now))
        conn.execute("UPDATE catalog_series SET identity_state='manual', revision=revision+1, updated_at=?"
                     " WHERE uuid=?", (now, series_uuid))
        _log(conn, series_uuid, "series", series_uuid, action, before=replaced, after={namespace: value})
    return series_uuid
