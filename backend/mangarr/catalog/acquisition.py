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
"""

from __future__ import annotations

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
class PlannedChapter:
    uuid: str
    label: str
    kind: str
    releases: list[UsableRelease] = field(default_factory=list)
    held: str = ""
    extra: bool = False


@dataclass
class Plan:
    series_uuid: str
    chapters: dict[str, PlannedChapter]          # label -> chapter
    release_label: dict[tuple[str, str], str]    # (provider, release id) -> label (usable only)
    release: dict[tuple[str, str], UsableRelease]
    any_labels: dict[tuple[str, str], set[str]]  # every non-rejected mapping, for warnings


def build_plan(store: CatalogStore, series_uuid: str, *, extras: bool = False) -> Plan:
    with store.read() as conn:
        series_uuid = store.resolve_uuid(conn, series_uuid)
        rows = conn.execute(
            "SELECT m.id, m.relation, m.state, m.decided_by, m.revision, c.uuid, c.label, c.kind,"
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
        if (row["state"] == "confirmed" and row["decided_by"] == "manual" and row["active"]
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
    for ch in chapters.values():
        if ch.extra and not extras:
            ch.releases = []
            ch.held = HELD_EXTRA
        elif not ch.releases:
            ch.held = HELD_PARTS
    held_extras = {label for label, ch in chapters.items() if ch.held == HELD_EXTRA}
    for key in [k for k, label in release_label.items() if label in held_extras]:
        del release_label[key]
        del release[key]
    ordered = dict(sorted(chapters.items(), key=lambda kv: sort_key(kv[0])))
    return Plan(series_uuid, ordered, release_label, release, dict(any_labels))


def mapping_current(store: CatalogStore, mapping_id: int, revision: int) -> bool:
    """True when a mapping is still confirmed at the same revision."""
    with store.read() as conn:
        row = conn.execute("SELECT state, revision FROM catalog_mappings WHERE id=?", (mapping_id,)).fetchone()
    return row is not None and row["state"] == "confirmed" and row["revision"] == revision
