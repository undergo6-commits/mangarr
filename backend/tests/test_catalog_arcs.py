"""Fork (2026-12-10): story-arc titles like "Rift (1)" are not chapter parts (Kubera)."""

from __future__ import annotations

from mangarr.catalog import repair, review
from mangarr.catalog.observations import SeriesRef, record
from mangarr.catalog.store import CatalogStore
from tests.test_catalog_reconcile import r, src


def _kubera(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    a = [r(140.0, "Chapter 140", ext="a140"), r(141.0, "Chapter 141 - Rift (1)", ext="a141"),
         r(142.0, "Chapter 142 - Rift (2)", ext="a142"), r(143.0, "Chapter 143", ext="a143")]
    b = [r(float(n), f"Chapter {n}", ext=f"b{n}") for n in range(140, 144)]
    return store, record(store, SeriesRef(1, title="K"), [src("a", a), src("b", b)])


def _relations(store):
    with store.read() as conn:
        return {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT r.external_release_id, c.label, m.relation FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid JOIN catalog_releases r ON r.id=m.release_id")}


def test_an_arc_marker_on_a_chapter_listed_once_is_the_whole_chapter(tmp_path):
    store, uuid = _kubera(tmp_path)
    rel = _relations(store)
    assert rel["a141"] == ("141", "exact") and rel["a142"] == ("142", "exact")
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "split"]


def test_old_split_confirmations_from_arc_markers_are_found_and_undone(tmp_path):
    store, uuid = _kubera(tmp_path)
    with store.write() as conn:  # what the old rules plus "chapters in parts: yes" left behind
        conn.execute("UPDATE catalog_mappings SET relation='split_part', part_index=1, state='confirmed',"
                     " decided_by='manual', method='split-marker' WHERE release_id ="
                     " (SELECT id FROM catalog_releases WHERE external_release_id='a141')")
    found = repair.split_conflicts(store, uuid)
    assert [(f["label"], f["part"]) for f in found] == [("141", 1)]
    assert repair.undo_split_conflicts(store, uuid) == 1
    assert _relations(store)["a141"] == ("141", "exact")
    assert repair.split_conflicts(store, uuid) == []
