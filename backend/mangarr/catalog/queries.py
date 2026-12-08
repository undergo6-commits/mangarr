"""Read-side views of the catalog (no writes)."""

from __future__ import annotations

import json

from .store import CatalogStore

ROW_FILTERS = ("all", "gaps", "disagree", "review")


def series_matrix(store: CatalogStore, series_uuid: str, *, row_filter: str = "all",
                  offset: int = 0, limit: int = 200) -> dict | None:
    """Chapter rows x provider columns for one series.

    Columns are provider entries; each cell lists the releases mapped to that
    chapter on that provider (a provider may carry several groups' copies).
    ``row_filter``: "gaps" keeps rows some answering provider doesn't list,
    "disagree" keeps rows whose releases carry different original labels.
    """
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        series = conn.execute("SELECT * FROM catalog_series WHERE uuid=?", (series_uuid,)).fetchone()
        if series is None:
            return None
        columns = []
        for ps in conn.execute(
            "SELECT ps.*, p.display_name FROM catalog_provider_series ps"
            " JOIN catalog_providers p ON p.key=ps.provider_key"
            " WHERE ps.series_uuid=? AND ps.active=1 ORDER BY ps.provider_key", (series_uuid,)
        ):
            last = conn.execute(
                "SELECT outcome, observed_at, release_count, error FROM catalog_observations"
                " WHERE provider_series_id=? ORDER BY observed_at DESC, id DESC LIMIT 1", (ps["id"],)
            ).fetchone()
            listed = conn.execute(
                "SELECT COUNT(*) FROM catalog_releases WHERE provider_series_id=? AND listed=1",
                (ps["id"],),
            ).fetchone()[0]
            columns.append({
                "id": ps["id"],
                "provider": ps["provider_key"],
                "name": ps["display_name"] or ps["provider_key"],
                "external_series_id": ps["external_series_id"],
                "title": ps["title"],
                "url": ps["url"],
                "listed": listed,
                "last_success": ps["last_success"],
                "last_outcome": dict(last) if last else None,
            })
        answered = {c["id"] for c in columns if c["listed"]}

        chapters = conn.execute(
            "SELECT * FROM catalog_chapters WHERE series_uuid=? AND state != 'rejected'"
            " ORDER BY sort_key, label", (series_uuid,)
        ).fetchall()
        cells: dict[str, dict[int, list[dict]]] = {}
        for m in conn.execute(
            "SELECT m.id AS mapping_id, m.chapter_uuid, m.state, m.relation, m.part_index, m.method,"
            " m.evidence, m.decided_by, m.revision,"
            " r.id AS release_id, r.provider_series_id, r.external_release_id, r.raw_label,"
            " r.raw_name, r.title, r.parsed_number, r.group_name, r.url, r.listed"
            " FROM catalog_mappings m JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=? AND m.state != 'rejected' AND ps.active=1", (series_uuid,)
        ):
            cells.setdefault(m["chapter_uuid"], {}).setdefault(m["provider_series_id"], []).append({
                "mapping_id": m["mapping_id"],
                "release_id": m["release_id"],
                "part": m["part_index"],
                "revision": m["revision"],
                "external_release_id": m["external_release_id"],
                "raw_label": m["raw_label"],
                "raw_name": m["raw_name"],
                "title": m["title"],
                "parsed_number": m["parsed_number"],
                "group": m["group_name"],
                "url": m["url"],
                "listed": bool(m["listed"]),
                "state": m["state"],
                "relation": m["relation"],
                "method": m["method"],
                "decided_by": m["decided_by"],
                "evidence": _json(m["evidence"]),
            })

        rows = []
        visible = gaps = 0
        for ch in chapters:
            by_provider = cells.get(ch["uuid"], {})
            if not by_provider:
                continue  # nothing listed maps here (unlinked entries, withdrawn decisions)
            listed_here = {pid for pid, items in by_provider.items() if any(i["listed"] for i in items)}
            gap = bool(answered - listed_here)
            visible += 1
            gaps += gap
            labels = {i["raw_label"] for items in by_provider.values() for i in items if i["raw_label"]}
            parts = max((i["part"] or 0 for items in by_provider.values() for i in items), default=0)
            disagree = len(labels) > 1 or parts > 0 or any(
                i["relation"] != "exact" for items in by_provider.values() for i in items)
            needs_review = any(i["state"] == "proposed" and i["method"] != "label-agreement"
                               for items in by_provider.values() for i in items)
            if row_filter == "gaps" and not gap:
                continue
            if row_filter == "disagree" and not disagree:
                continue
            if row_filter == "review" and not needs_review:
                continue
            rows.append({
                "uuid": ch["uuid"],
                "label": ch["label"],
                "title": ch["title"],
                "kind": ch["kind"],
                "state": ch["state"],
                "decided_by": ch["decided_by"],
                "gap": gap,
                "disagree": disagree,
                "parts": parts,
                "needs_review": needs_review,
                "cells": {str(pid): items for pid, items in by_provider.items()},
            })
        total = len(rows)
        rows = rows[offset:offset + limit]

        unresolved = [dict(r) for r in conn.execute(
            "SELECT u.reason, r.id AS release_id, r.external_release_id, r.raw_label, r.raw_name,"
            " r.title, r.parsed_number, r.group_name, ps.id AS provider_series_id, ps.provider_key"
            " FROM catalog_unresolved u JOIN catalog_releases r ON r.id=u.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE ps.series_uuid=? AND ps.active=1 ORDER BY ps.provider_key, r.parsed_number", (series_uuid,)
        )]
        from .review import rejected_releases

        rejected = rejected_releases(conn, series_uuid)
        notes_row = conn.execute("SELECT value FROM meta WHERE key=?", (f"notes:{series_uuid}",)).fetchone()
        counts = {
            "chapters": visible,
            "gaps": gaps,
            "unresolved": len(unresolved),
        }
    return {
        "series": {"uuid": series["uuid"], "title": series["title"], "revision": series["revision"]},
        "columns": columns,
        "rows": rows,
        "total_rows": total,
        "offset": offset,
        "limit": limit,
        "unresolved": unresolved,
        "rejected": rejected,
        "notes": _json(notes_row["value"]) if notes_row else [],
        "counts": counts,
    }


def _json(text: str):
    try:
        return json.loads(text or "{}")
    except ValueError:
        return {}


def status(store: CatalogStore) -> dict:
    with store.read() as conn:
        def count(sql: str) -> int:
            return conn.execute(sql).fetchone()[0]

        return {
            "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "series": count("SELECT COUNT(*) FROM catalog_series"),
            "providers": count("SELECT COUNT(*) FROM catalog_providers"),
            "provider_entries": count("SELECT COUNT(*) FROM catalog_provider_series"),
            "releases": count("SELECT COUNT(*) FROM catalog_releases"),
            "releases_with_raw_label": count(
                "SELECT COUNT(*) FROM catalog_releases WHERE raw_label IS NOT NULL"),
            "chapters": count("SELECT COUNT(*) FROM catalog_chapters"),
            "mappings": count("SELECT COUNT(*) FROM catalog_mappings"),
            "unresolved": count("SELECT COUNT(*) FROM catalog_unresolved"),
            "manual_decisions": count(
                "SELECT COUNT(*) FROM catalog_decisions WHERE revoked_at IS NULL"),
            "last_observation": conn.execute(
                "SELECT MAX(observed_at) FROM catalog_observations").fetchone()[0],
            "failed_observations_24h": count(
                "SELECT COUNT(*) FROM catalog_observations WHERE outcome='failed'"
                " AND observed_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 day')"),
        }
