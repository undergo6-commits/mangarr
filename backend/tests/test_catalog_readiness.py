"""Fork: Batch 2.5 — manual-only downloads, held extras, readiness, removal checks."""

from __future__ import annotations

from tests.test_catalog_reconcile import auto_split  # noqa: F401 (fixture)

from datetime import datetime, timedelta, timezone
from pathlib import Path

from mangarr.catalog import review
from mangarr.catalog.acquisition import HELD_EXTRA, build_plan
from mangarr.catalog.observations import ProviderObs, SeriesRef, record
from mangarr.catalog.readiness import collected_complete, readiness, record_collection
from mangarr.catalog.store import CatalogStore
from tests.test_catalog_plan import _release_id, accept_all, make
from tests.test_catalog_reconcile import r, src


def clean(tmp_path: Path):
    """Two sources that agree on chapters 1-5, nothing else."""
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="Clean", mangaupdates_id=42), [
        src("mangadex", [r(float(n), raw=str(n), ext=f"md{n}") for n in range(1, 6)]),
        src("suwa-1", [r(float(n), f"Chapter {n}", ext=f"s{n}") for n in range(1, 6)]),
    ])
    return store, uuid


# ------------------------------------------------------------ downloads

def test_automatic_confirmations_reach_downloads_only_while_switched_on(tmp_path):
    from mangarr.catalog import verify

    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"offset"})
    assert ("suwa-1", "s0") in build_plan(store, uuid).release
    with store.write() as conn:  # as if confirmed automatically
        conn.execute("UPDATE catalog_mappings SET decided_by='auto' WHERE decided_by='manual'")
    assert ("suwa-1", "s0") in build_plan(store, uuid).release
    verify.set_auto(store, False)  # the off switch returns them to proposals
    assert build_plan(store, uuid).release == {}


def test_extras_are_held_until_allowed(tmp_path):
    store, uuid = make(tmp_path)
    review.map_release(store, _release_id(store, "s0"), [{"label": "100.5", "relation": "extra"}])
    plan = build_plan(store, uuid)
    assert plan.chapters["100.5"].held == HELD_EXTRA and plan.chapters["100.5"].extra
    assert ("suwa-1", "s0") not in plan.release and ("suwa-1", "s0") not in plan.release_label
    allowed = build_plan(store, uuid, extras=True)
    assert allowed.release_label[("suwa-1", "s0")] == "100.5"
    assert not allowed.chapters["100.5"].held


# ------------------------------------------------------------ readiness

def test_linked_is_not_collected(tmp_path):
    store, uuid = clean(tmp_path)
    state = readiness(store, uuid)
    assert state["state"] == "not_checked" and not state["bulk_ok"]
    assert uuid not in collected_complete(store)


def test_open_questions_need_review_then_ready(tmp_path):
    store, uuid = clean(tmp_path)
    record_collection(store, uuid, "complete", 2, 2)
    state = readiness(store, uuid)
    assert state["state"] == "needs_review" and state["questions"] >= 1
    accept_all(store, uuid)
    state = readiness(store, uuid)
    assert state["state"] == "ready" and state["bulk_ok"], state
    assert state["downloadable"] == 5 and state["identity"] == "matched"
    assert uuid in collected_complete(store)


def test_partial_failed_and_old_collections(tmp_path):
    store, uuid = clean(tmp_path)
    accept_all(store, uuid)
    record_collection(store, uuid, "partial", 2, 1, "suwa-1: timeout")
    assert readiness(store, uuid)["state"] == "update_needed"
    assert uuid not in collected_complete(store)
    record_collection(store, uuid, "failed", 2, 0)
    assert readiness(store, uuid)["state"] == "insufficient"
    record_collection(store, uuid, "complete", 2, 2)
    later = datetime.now(timezone.utc) + timedelta(days=31)
    assert readiness(store, uuid, now=later)["state"] == "update_needed"


def test_chapters_combinable_from_parts_are_not_held(tmp_path, auto_split):
    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"split"})
    record_collection(store, uuid, "complete", 3, 3)
    state = readiness(store, uuid)
    assert state["held_parts"] == 0 and not state["bulk_ok"]  # other questions still open


def test_parts_with_an_unknown_count_stay_held(tmp_path, auto_split):
    from mangarr.catalog.acquisition import HELD_PARTS

    store, uuid = make(tmp_path)
    accept_all(store, uuid, {"split"})
    with store.write() as conn:  # nobody says how many parts there are
        conn.execute("UPDATE catalog_mappings SET evidence='{}' WHERE relation='split_part'")
    plan = build_plan(store, uuid)
    assert plan.chapters["3"].held == HELD_PARTS and not plan.chapters["3"].part_sets


# ------------------------------------------------------- removal checks

def _listed(store, ext):
    with store.read() as conn:
        return conn.execute("SELECT listed FROM catalog_releases WHERE external_release_id=?",
                            (ext,)).fetchone()["listed"]


def test_group_choice_never_makes_a_release_look_removed(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    a, b = r(1.0, raw="1", ext="groupA"), r(1.0, raw="1", ext="groupB")
    uuid = record(store, SeriesRef(1, title="G"), [src("mangadex", [a])])
    ref = SeriesRef(1, catalog_uuid=uuid, title="G")
    # the group choice now picks B, but A is still on the site
    record(store, ref, [ProviderObs(provider_key="mangadex", external_series_id="x", outcome="complete",
                                    releases=[b], present_ids=frozenset({"groupA", "groupB"}))])
    assert _listed(store, "groupA") == 1
    # A really disappeared from the site
    record(store, ref, [ProviderObs(provider_key="mangadex", external_series_id="x", outcome="complete",
                                    releases=[b], present_ids=frozenset({"groupB"}))])
    assert _listed(store, "groupA") == 0


def test_hand_confirmed_chapters_get_their_kind_corrected(tmp_path):
    store, uuid = clean(tmp_path)
    accept_all(store, uuid)
    with store.write() as conn:  # as an older rule left it
        conn.execute("UPDATE catalog_chapters SET kind='extra' WHERE label='3'")
    assert build_plan(store, uuid).chapters["3"].held == HELD_EXTRA
    record(store, SeriesRef(1, catalog_uuid=uuid, title="Clean", mangaupdates_id=42), [
        src("mangadex", [r(float(n), raw=str(n), ext=f"md{n}") for n in range(1, 6)]),
        src("suwa-1", [r(float(n), f"Chapter {n}", ext=f"s{n}") for n in range(1, 6)]),
    ])
    plan = build_plan(store, uuid)
    assert not plan.chapters["3"].held and plan.chapters["3"].releases


def test_known_labels_include_unconfirmed_and_unplaced_chapters(tmp_path):
    from mangarr.catalog.readiness import known_labels

    store, uuid = clean(tmp_path)
    ref = SeriesRef(1, catalog_uuid=uuid, title="Clean", mangaupdates_id=42)
    record(store, ref, [  # chapter 6 appears on one site only: waiting, not confirmed
        src("mangadex", [r(float(n), raw=str(n), ext=f"md{n}") for n in range(1, 7)]),
        src("suwa-1", [r(float(n), f"Chapter {n}", ext=f"s{n}") for n in range(1, 6)]),
    ])
    known = known_labels(store, uuid)
    assert {"1", "5", "6"} <= known and "7" not in known and "1.1" not in known
