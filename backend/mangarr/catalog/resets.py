"""Numbering resets (2026-12-10): a site whose numbering restarts.

Some sites restart at chapter 1 for a new season ("Season 2 Chapter 1").
Mangarr numbers chapters continuously, so this proposes, per site, that
each later season continues after the previous one ("Season 2 Chapter 1"
becomes chapter 113 when season 1 ends at 112). It is only ever a question:
nothing changes until you accept it, and the original numbering stays on
the release (and in the mapping's evidence).

Only explicit season markers in a release's name count ("Season 2",
"S2"); a list that merely goes down in number is not a reset. Releases
before the first marked season are season 1. Chapter 0 of a later season
(a prologue) is left as it is: it has no continuous place of its own.
"""

from __future__ import annotations

import json
import math
from itertools import pairwise
import re
import uuid
from collections import defaultdict

from .labels import label_from_number, sort_key
from .reconcile import propose
from .store import CatalogStore, utcnow

RESET_PREFIX = "reset|"
_SEASON = re.compile(r"(?i)\b(?:season|s)\s*0*(\d{1,2})\b")
MIN_PREVIOUS = 3  # the previous season must have reached at least this chapter


def season_of(*texts: str | None) -> int | None:
    """The first season marker, searching the texts in order. Fork: one
    search over the texts joined by NUL, which no marker can span (whitespace
    in the pattern never matches it), so the leftmost match is still the first text's."""
    m = _SEASON.search("\0".join(t for t in texts if t))
    return int(m.group(1)) if m else None


def _declined(conn, series_uuid: str) -> set[str]:
    return {r["entity_id"] for r in conn.execute(
        "SELECT entity_id FROM catalog_decisions WHERE series_uuid=? AND entity_type='reset'"
        " AND action='decline' AND revoked_at IS NULL", (series_uuid,))}


def find(conn, series_uuid: str) -> list[dict]:
    """One proposal per site whose numbering restarts, not yet decided."""
    declined = _declined(conn, series_uuid)
    rows = conn.execute(
        "SELECT r.id, r.raw_label, r.raw_name, r.title, r.parsed_number, ps.id AS ps_id,"
        " ps.provider_key, p.display_name"
        " FROM catalog_releases r JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
        " JOIN catalog_providers p ON p.key=ps.provider_key"
        " WHERE ps.series_uuid=? AND ps.active=1 AND r.listed=1 AND r.parsed_number IS NOT NULL",
        (series_uuid,)).fetchall()
    current: dict[int, list] | None = None  # fork: read only when a site has seasons
    by_site: dict[int, list] = defaultdict(list)
    for r in rows:
        by_site[r["ps_id"]].append(r)
    out = []
    for ps_id, rels in by_site.items():
        if str(ps_id) in declined:
            continue
        seasons: dict[int, list] = defaultdict(list)
        for r in rels:
            seasons[season_of(r["raw_name"], r["title"], r["raw_label"]) or 1].append(r)
        if len(seasons) < 2:
            continue
        if current is None:
            current = defaultdict(list)
            for m in conn.execute(
                    "SELECT m.release_id, c.label, m.decided_by, m.state FROM catalog_mappings m"
                    " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid WHERE c.series_uuid=?", (series_uuid,)):
                current[m["release_id"]].append(m)
        offset, moves, segments, ok = 0.0, [], [], True
        order = sorted(seasons)
        for prev, season in pairwise(order):
            top = max(math.floor(r["parsed_number"]) for r in seasons[prev])
            low = min(r["parsed_number"] for r in seasons[season])
            if top < MIN_PREVIOUS or low > 2:  # not a restart: already continuous, or too short
                ok = False
                break
            offset += top
            moved = [r for r in seasons[season] if r["parsed_number"] >= 1]
            for r in moved:
                label = label_from_number(r["parsed_number"] + offset)
                done = any(m["label"] == label and m["decided_by"] == "manual" and m["state"] == "confirmed"
                           for m in current[r["id"]])
                if label and not done:
                    moves.append({"release_id": r["id"], "label": label, "season": season,
                                  "original": label_from_number(r["parsed_number"])})
            if moved:
                nums = sorted(r["parsed_number"] for r in moved)
                segments.append({"season": season, "first": label_from_number(nums[0]),
                                 "last": label_from_number(nums[-1]),
                                 "becomes_first": label_from_number(nums[0] + offset),
                                 "becomes_last": label_from_number(nums[-1] + offset)})
        if not ok or not moves:
            continue
        name = rels[0]["display_name"] or rels[0]["provider_key"]
        parts = "; ".join(f"season {s['season']} chapters {s['first']}–{s['last']} become "
                          f"{s['becomes_first']}–{s['becomes_last']}" for s in segments)
        out.append({
            "key": f"{RESET_PREFIX}{ps_id}", "kind": "reset", "ps_id": ps_id, "count": len(moves),
            "segments": segments, "moves": moves,
            "sentence": (f"{name.split(' (')[0]} starts its numbering again for each season. Number the "
                         f"chapters continuously ({parts})? The site's own numbers stay visible."),
            "answers": {"accept": "Yes, continuous", "reject": "No, keep its numbers"},
        })
    return out


def decide(store: CatalogStore, series_uuid: str, ps_id: int, accept: bool,
           expected_count: int | None = None) -> dict:
    """Accept: map every release of the later seasons to its continuous
    chapter (your decision, logged, undoable per release). Reject: don't
    ask about this site again (revocable)."""
    from .review import ReviewError, _log

    with store.write() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        item = next((i for i in find(conn, series_uuid) if i["ps_id"] == ps_id), None)
        if item is None:
            raise ReviewError("nothing left to decide for this site (it may have changed)")
        if expected_count is not None and expected_count != item["count"]:
            raise ReviewError("the proposals changed since you looked; reload and review again")
        if not accept:
            _log(conn, series_uuid, "reset", ps_id, "decline", after={"count": item["count"]})
            return {"decided": 0, "state": "declined"}
        now = utcnow()
        for mv in item["moves"]:
            cid = str(uuid.uuid5(uuid.UUID(series_uuid), f"chapter:{mv['label']}"))
            conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (mv["release_id"],))
            conn.execute(
                "INSERT INTO catalog_chapters (uuid, series_uuid, label, sort_key, state, decided_by,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'confirmed', 'manual', ?, ?)"
                " ON CONFLICT (uuid) DO UPDATE SET state=CASE WHEN state='rejected' THEN 'confirmed'"
                " ELSE state END", (cid, series_uuid, mv["label"], sort_key(mv["label"]), now, now))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, part_index, state,"
                " method, evidence, decided_by, created_at, updated_at)"
                " VALUES (?, ?, 'offset', NULL, 'confirmed', 'manual', ?, 'manual', ?, ?)",
                (mv["release_id"], cid, json.dumps({"reset": {"season": mv["season"],
                                                              "original": mv["original"]}}), now, now))
        _log(conn, series_uuid, "reset", ps_id, "accept",
             after={"moves": [{k: m[k] for k in ("release_id", "label", "original")} for m in item["moves"]]})
        propose(conn, series_uuid)
    return {"decided": item["count"], "state": "confirmed"}
