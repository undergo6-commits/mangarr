"""One-off repairs of catalog decisions.

offset_conflicts: until reconcile looked at decided releases too, confirming
"all sites agree" before a site's "different numbering" question removed the
clue for that numbering, and the site was re-proposed by plain number (its
"Ep. 101" as chapter 101 instead of 100). A later "sites agree" confirmation
then confirmed those. This finds confirmed agreement mappings that the
current rules see as a different-numbering match to another chapter, and can
put them back to undecided so the right question is asked again.

split_conflicts (2026-12-10): until a split needed some site to list a
chapter more than once, a story-arc title like "Rift (1)" on chapter 141 was
read as part 1 of chapter 141 (Kubera). Confirming "chapters in parts" then
confirmed those. This finds confirmed split parts whose site lists that
chapter only once, and can put them back to undecided.
"""

from __future__ import annotations

import math

from collections import defaultdict

from .reconcile import build_rels, plan, propose
from .review import _log
from .store import CatalogStore

AGREEMENT_METHODS = ("label-agreement", "number-agreement")


def offset_conflicts(store: CatalogStore, series_uuid: str) -> list[dict]:
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT r.*, ps.provider_key FROM catalog_releases r"
            " JOIN catalog_provider_series ps ON ps.id = r.provider_series_id"
            " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1", (series_uuid,)).fetchall()
        confirmed = {m["release_id"]: m for m in conn.execute(
            "SELECT m.id, m.release_id, m.method, c.label FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid WHERE c.series_uuid=? AND m.decided_by='manual'"
            " AND m.state='confirmed' AND m.method IN (?, ?)", (series_uuid, *AGREEMENT_METHODS))}
    rels = build_rels(rows)
    proposals, _, _ = plan(rels)
    by_id = {r.id: r for r in rels}
    out = []
    for rid, m in confirmed.items():
        props = proposals.get(rid) or []
        if len(props) == 1 and props[0].relation == "offset" and props[0].label != m["label"]:
            out.append({"mapping_id": m["id"], "release_id": rid, "provider": by_id[rid].provider,
                        "confirmed_as": m["label"], "should_be": props[0].label,
                        "text": by_id[rid].text[:80]})
    return out


def undo_offset_conflicts(store: CatalogStore, series_uuid: str) -> int:
    """Put the conflicting confirmations back to undecided (logged); the
    different-numbering question is then asked again."""
    found = offset_conflicts(store, series_uuid)
    if not found:
        return 0
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        conn.executemany("DELETE FROM catalog_mappings WHERE id=?", [(f["mapping_id"],) for f in found])
        by_provider: dict[str, int] = defaultdict(int)
        for f in found:
            by_provider[f["provider"]] += 1
        _log(conn, series_uuid, "repair", "offset_conflicts", "undo",
             before={"mappings": found}, after={"by_provider": dict(by_provider)},
             reason="confirmed by plain number, but the site numbers chapters differently")
        propose(conn, series_uuid)
    return len(found)


def undo_pattern_confirmations(store: CatalogStore, series_uuid: str, key: str = "all|agree") -> int:
    """Undo every confirmation made by accepting a pattern question (default:
    "sites agree") for one series: those mappings go back to undecided and are
    proposed again with the current rules. Mappings you changed by hand since
    are left alone. Logged."""
    import json

    from .store import utcnow

    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        ids: set[int] = set()
        decisions = conn.execute(
            "SELECT id, after FROM catalog_decisions WHERE series_uuid=? AND entity_type='pattern'"
            " AND entity_id=? AND action='accept' AND revoked_at IS NULL", (series_uuid, key)).fetchall()
        for d in decisions:
            ids.update((json.loads(d["after"] or "{}")).get("mappings", []))
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        changed = conn.execute(
            f"UPDATE catalog_mappings SET state='proposed', decided_by='auto', revision=revision+1, updated_at=?"
            f" WHERE id IN ({marks}) AND decided_by='manual' AND state='confirmed' AND method != 'manual'",
            (utcnow(), *ids)).rowcount
        conn.executemany("UPDATE catalog_decisions SET revoked_at=? WHERE id=?",
                         [(utcnow(), d["id"]) for d in decisions])
        _log(conn, series_uuid, "repair", key, "undo", after={"mappings": changed},
             reason="undo a pattern confirmation so it is proposed again with the current rules")
        propose(conn, series_uuid)
    return changed


def split_conflicts(store: CatalogStore, series_uuid: str) -> list[dict]:
    """Confirmed split parts (from a pattern, not set by hand) whose site
    lists only one release for that chapter number."""
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT m.id, m.release_id, c.label, m.part_index, r.parsed_number, r.provider_series_id,"
            " ps.provider_key, coalesce(r.raw_name, r.title, r.raw_label, '') AS text"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=? AND m.relation='split_part' AND m.state='confirmed'"
            " AND m.method != 'manual'", (series_uuid,)).fetchall()
        if not rows:
            return []
        counts: dict[tuple[int, int], int] = defaultdict(int)
        for r in conn.execute(
                "SELECT r.provider_series_id, r.parsed_number FROM catalog_releases r"
                " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
                " WHERE ps.series_uuid=? AND r.listed=1 AND r.parsed_number IS NOT NULL", (series_uuid,)):
            counts[(r["provider_series_id"], math.floor(r["parsed_number"]))] += 1
    out = []
    for r in rows:
        if r["parsed_number"] is None:
            continue
        if counts[(r["provider_series_id"], math.floor(r["parsed_number"]))] <= 1:
            out.append({"mapping_id": r["id"], "release_id": r["release_id"], "provider": r["provider_key"],
                        "label": r["label"], "part": r["part_index"], "text": r["text"][:80]})
    return out


def undo_split_conflicts(store: CatalogStore, series_uuid: str) -> int:
    """Put those confirmations back to undecided (logged); they are proposed
    again with the current rules (usually as the whole chapter)."""
    found = split_conflicts(store, series_uuid)
    if not found:
        return 0
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        ids = [f["mapping_id"] for f in found]
        conn.execute(f"DELETE FROM catalog_mappings WHERE id IN ({','.join('?' * len(ids))})", ids)
        _log(conn, series_uuid, "repair", "split_conflicts", "undo", before={"mappings": found},
             after={"count": len(found)}, reason="a part marker in the title, but the site lists the chapter once")
        propose(conn, series_uuid)
    return len(found)


def part_confirmations(store: CatalogStore, series_uuid: str) -> dict:
    """Confirmed "part" mappings (2026-12-10: automatic splits are off).
    ``undo``: from the "chapters in parts" step or the grouped "whole or
    part 1?" question; ``kept``: set by hand on a single release."""
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT m.id, m.method, m.evidence, c.label, m.part_index, ps.provider_key,"
            " coalesce(r.raw_name, r.title, r.raw_label, '') AS text"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=? AND m.relation='split_part' AND m.state='confirmed'",
            (series_uuid,)).fetchall()
    undo, kept = [], []
    for r in rows:
        item = {"mapping_id": r["id"], "label": r["label"], "part": r["part_index"],
                "provider": r["provider_key"], "text": r["text"][:80]}
        grouped = r["method"] == "manual" and '"part 1 only"' in (r["evidence"] or "")
        (undo if r["method"] != "manual" or grouped else kept).append(item)
    return {"undo": undo, "kept": kept}


def undo_part_confirmations(store: CatalogStore, series_uuid: str) -> int:
    """Put the ``undo`` ones back to undecided (logged); each release is then
    proposed again as its own chapter."""
    found = part_confirmations(store, series_uuid)["undo"]
    if not found:
        return 0
    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        ids = [f["mapping_id"] for f in found]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            conn.execute(f"DELETE FROM catalog_mappings WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        _log(conn, series_uuid, "repair", "part_confirmations", "undo", before={"mappings": found},
             after={"count": len(found)}, reason="the sites don't split chapters: parts are no longer proposed")
        propose(conn, series_uuid)
    return len(found)
