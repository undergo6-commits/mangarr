"""What downloads may use, from your confirmed mappings (Batch 2).

Only mappings you confirmed by hand count (state confirmed, decided_by
manual): an automatically verified mapping never reaches downloads until
that is switched on explicitly (Batch 2.5). Extras are held unless the
caller allows them (your choice: hold extras until you set a preference). A release qualifies when it is
listed on an active source entry and confirmed as exactly one chapter
(exact, offset or extra). Parts and combined releases never qualify on
their own; a chapter whose only confirmed releases are parts is "held",
waiting for a whole release (your choice: prefer a whole release, else
hold). Each usable release carries its mapping revision so an install can
check that nothing changed while it downloaded.

Fork (2026-12-10): a held chapter can still be downloaded by combining its
parts into one file when ONE site has every part confirmed (by you) for
that chapter and the number of parts is known: from the proposal's
evidence, or two sites ending on the same last part. A whole release always
comes first; parts are only used when no source has a whole one.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field

from .labels import sort_key
from .store import CatalogStore

ONE_TO_ONE = ("exact", "offset", "extra")
HELD_PARTS = "only available in parts or combined with other chapters; waiting for a whole release"
HELD_EXTRA = "an extra; held until you choose whether to download extras"


@dataclass
class UsableRelease:
    provider: str
    external_series_id: str
    external_release_id: str
    raw_label: str | None
    parsed_number: float | None
    relation: str
    mapping_id: int
    revision: int


@dataclass
class PartSet:
    """Every part of one chapter on one site, in reading order."""
    provider: str
    external_series_id: str
    release_ids: list[str]


PARTS_PREFIX = "parts:"


def parts_payload(release_ids: list[str]) -> str:
    """The download payload for a chapter combined from parts."""
    return PARTS_PREFIX + json.dumps([str(r) for r in release_ids])


def parse_parts_payload(payload: str | None) -> list[str] | None:
    if not payload or not payload.startswith(PARTS_PREFIX):
        return None
    try:
        ids = json.loads(payload[len(PARTS_PREFIX):])
    except ValueError:
        return None
    return [str(i) for i in ids] if isinstance(ids, list) and len(ids) >= 2 else None


@dataclass
class PlannedChapter:
    uuid: str
    label: str
    kind: str
    releases: list[UsableRelease] = field(default_factory=list)
    held: str = ""
    extra: bool = False
    part_sets: list[PartSet] = field(default_factory=list)


@dataclass
class Plan:
    series_uuid: str
    chapters: dict[str, PlannedChapter]          # label -> chapter
    release_label: dict[tuple[str, str], str]    # (provider, release id) -> label (usable only)
    release: dict[tuple[str, str], UsableRelease]
    any_labels: dict[tuple[str, str], set[str]]  # every non-rejected mapping, for warnings
    # (provider, tuple of part release ids) -> label, for combined downloads
    parts_label: dict[tuple[str, tuple[str, ...]], str] = field(default_factory=dict)

    def label_for(self, provider: str, payload: str) -> str | None:
        """The chapter a download payload is confirmed for (whole release or parts)."""
        ids = parse_parts_payload(payload)
        if ids is not None:
            return self.parts_label.get((provider, tuple(ids)))
        return self.release_label.get((provider, str(payload)))


def build_plan(store: CatalogStore, series_uuid: str, *, extras: bool = False) -> Plan:
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT m.id, m.relation, m.state, m.decided_by, m.revision, m.part_index, m.evidence,"
            " c.uuid, c.label, c.kind,"
            " c.state AS chapter_state, r.external_release_id, r.raw_label, r.parsed_number, r.listed,"
            " ps.provider_key, ps.external_series_id, ps.active"
            " FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " JOIN catalog_releases r ON r.id=m.release_id"
            " JOIN catalog_provider_series ps ON ps.id=r.provider_series_id"
            " WHERE c.series_uuid=?", (series_uuid,)).fetchall()
    chapters: dict[str, PlannedChapter] = {}
    release_label: dict[tuple[str, str], str] = {}
    release: dict[tuple[str, str], UsableRelease] = {}
    any_labels: dict[tuple[str, str], set[str]] = defaultdict(set)
    confirmed_by_release: dict[tuple[str, str], list] = defaultdict(list)
    for row in rows:
        key = (row["provider_key"], row["external_release_id"])
        if row["state"] != "rejected" and row["chapter_state"] != "rejected":
            any_labels[key].add(row["label"])
        # automatic confirmations count only while they're switched on (verify.set_auto
        # turns them back into proposals when switched off)
        if (row["state"] == "confirmed" and row["decided_by"] in ("manual", "auto") and row["active"]
                and row["listed"] and row["chapter_state"] != "rejected"):
            confirmed_by_release[key].append(row)
    for key, items in confirmed_by_release.items():
        for row in items:
            ch = chapters.setdefault(row["label"], PlannedChapter(row["uuid"], row["label"], row["kind"]))
            if row["kind"] == "extra" or row["relation"] == "extra":
                ch.extra = True
            if ch.extra and not extras:
                continue
            if len(items) == 1 and row["relation"] in ONE_TO_ONE:
                usable = UsableRelease(row["provider_key"], row["external_series_id"],
                                       row["external_release_id"], row["raw_label"], row["parsed_number"],
                                       row["relation"], row["id"], row["revision"])
                ch.releases.append(usable)
                release_label[key] = row["label"]
                release[key] = usable
    parts = _part_sets(confirmed_by_release)
    parts_label: dict[tuple[str, tuple[str, ...]], str] = {}
    for ch in chapters.values():
        if ch.extra and not extras:
            ch.releases = []
            ch.held = HELD_EXTRA
        elif not ch.releases:
            ch.part_sets = parts.get(ch.label, [])
            for ps in ch.part_sets:
                parts_label[(ps.provider, tuple(ps.release_ids))] = ch.label
            if not ch.part_sets:
                ch.held = HELD_PARTS
    held_extras = {label for label, ch in chapters.items() if ch.held == HELD_EXTRA}
    for key in [k for k, label in release_label.items() if label in held_extras]:
        del release_label[key]
        del release[key]
    ordered = dict(sorted(chapters.items(), key=lambda kv: sort_key(kv[0])))
    return Plan(series_uuid, ordered, release_label, release, dict(any_labels), parts_label)


def _part_sets(confirmed_by_release: dict) -> dict[str, list[PartSet]]:
    """label -> sites with every part of it confirmed (parts confirmed only
    for that chapter), when the number of parts is known."""
    by_site: dict[str, dict[tuple[str, str], dict[int, str]]] = defaultdict(lambda: defaultdict(dict))
    stated: dict[str, int] = {}
    for (provider, rid), items in confirmed_by_release.items():
        if len(items) != 1:
            continue
        row = items[0]
        if row["relation"] != "split_part" or not row["part_index"]:
            continue
        label = row["label"]
        by_site[label][(provider, row["external_series_id"])][int(row["part_index"])] = rid
        try:
            n = int(json.loads(row["evidence"] or "{}").get("parts") or 0)
        except (ValueError, TypeError, AttributeError):
            n = 0
        if n:
            stated[label] = max(stated.get(label, 0), n)
    out: dict[str, list[PartSet]] = {}
    for label, sites in by_site.items():
        total = stated.get(label)
        if total is None:
            # no stated count: two sites must end on the same last part
            lasts = [max(idx) for idx in sites.values()]
            top = max(lasts)
            total = top if lasts.count(top) >= 2 else None
        if not total or total < 2:
            continue
        for (provider, ext_series), idx in sorted(sites.items()):
            if set(idx) == set(range(1, total + 1)):
                out.setdefault(label, []).append(
                    PartSet(provider, ext_series, [idx[i] for i in range(1, total + 1)]))
    return out


def mapping_current(store: CatalogStore, mapping_id: int, revision: int) -> bool:
    """True when a mapping is still confirmed at the same revision."""
    with store.read() as conn:
        row = conn.execute("SELECT state, revision FROM catalog_mappings WHERE id=?", (mapping_id,)).fetchone()
    return row is not None and row["state"] == "confirmed" and row["revision"] == revision
