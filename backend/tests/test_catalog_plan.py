"""Fork: Batch 2 download plan — only confirmed whole releases are usable."""

from __future__ import annotations

from tests.test_catalog_reconcile import auto_split  # noqa: F401 (fixture)

from pathlib import Path

from mangarr.catalog import review
from mangarr.catalog.acquisition import build_plan, mapping_current
from mangarr.catalog.observations import SeriesRef, record
from mangarr.catalog.store import CatalogStore
from tests.test_catalog_reconcile import TITLES, r, src


def make(tmp_path: Path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    reference = [r(100.0 + i, raw=str(100 + i), title=t, ext=f"md{i}") for i, t in enumerate(TITLES)]
    shifted = [r(101.0 + i, f"Ep. {101 + i} - {t}", ext=f"s{i}") for i, t in enumerate(TITLES)]
    parts = [r(3.1, "Chapter 3.1", ext="p1"), r(3.2, "Chapter 3.2", ext="p2")]
    whole3 = [r(3.0, raw="3", ext="md3")]
    uuid = record(store, SeriesRef(1, title="A"), [
        src("mangadex", reference + whole3), src("suwa-1", shifted), src("weeb", parts)])
    return store, uuid


def accept_all(store, uuid, kinds=None):
    for p in review.patterns(store, uuid):
        if kinds is None or p["kind"] in kinds:
            review.decide_pattern(store, uuid, p["key"], accept=True)


def test_nothing_is_usable_until_confirmed(tmp_path):
    store, uuid = make(tmp_path)
    plan = build_plan(store, uuid)
    assert plan.chapters == {} and plan.release == {}
    # proposals still feed the legacy warnings
    assert plan.any_labels[("suwa-1", "s0")] == {"100"}


def test_confirmed_offset_release_is_usable_for_its_chapter(tmp_path):
    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"offset"})
    plan = build_plan(store, uuid)
    assert plan.release_label[("suwa-1", "s0")] == "100"
    usable = plan.release[("suwa-1", "s0")]
    assert usable.relation == "offset" and usable.parsed_number == 101.0
    assert mapping_current(store, usable.mapping_id, usable.revision)


def test_parts_only_chapter_is_combined_until_a_whole_release_is_confirmed(tmp_path, auto_split):
    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"split"})
    plan = build_plan(store, uuid)
    # not held: one site has every part, so the parts are combined into one file
    assert not plan.chapters["3"].held and not plan.chapters["3"].releases
    assert [(ps.provider, ps.release_ids) for ps in plan.chapters["3"].part_sets] == [("weeb", ["p1", "p2"])]
    assert plan.label_for("weeb", 'parts:["p1", "p2"]') == "3"
    assert ("weeb", "p1") not in plan.release
    # mangadex's lone "3" was left unplaced (whole or part 1?): you say it is the whole chapter
    rid = _release_id(store, "md3")
    review.map_release(store, rid, [{"label": "3", "relation": "exact"}])
    plan = build_plan(store, uuid)
    assert not plan.chapters["3"].held and not plan.chapters["3"].part_sets
    assert [u.provider for u in plan.chapters["3"].releases] == ["mangadex"]


def test_changed_mapping_is_not_current(tmp_path):
    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"offset"})
    usable = build_plan(store, uuid).release[("suwa-1", "s0")]
    review.map_release(store, _release_id(store, "s0"), [{"label": "105"}])
    assert not mapping_current(store, usable.mapping_id, usable.revision)
    assert build_plan(store, uuid).release_label[("suwa-1", "s0")] == "105"


def test_rejected_and_unlinked_releases_are_never_usable(tmp_path):
    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"offset"})
    review.reject_release(store, _release_id(store, "s1"))
    plan = build_plan(store, uuid)
    assert ("suwa-1", "s1") not in plan.release
    record(store, SeriesRef(1, catalog_uuid=uuid, title="A"), [], linked=[("mangadex", "x")])
    assert all(k[0] != "suwa-1" for k in build_plan(store, uuid).release)


def _release_id(store, ext):
    with store.read() as conn:
        return conn.execute("SELECT id FROM catalog_releases WHERE external_release_id=?", (ext,)).fetchone()[0]
