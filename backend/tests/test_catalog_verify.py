"""Fork: Batch 4 — automatic verification rules, measured in shadow mode."""

from __future__ import annotations

from mangarr.catalog import review
from mangarr.catalog.verify import backtest
from tests.test_catalog_review import _shifted_series


def _accept_all(store, uuid):
    for _ in range(3):
        for i in review.attention(store, uuid):
            if i["kind"] in ("agree", "offset"):
                review.decide_pattern(store, uuid, i["key"], True, i.get("count"))


def test_offset_rule_agrees_with_you(tmp_path):
    store, uuid = _shifted_series(tmp_path)
    _accept_all(store, uuid)
    result = backtest(store, uuid)
    assert result["stats"].get("agrees:offset", {}).get("bulk") == 8
    assert not [k for k in result["stats"] if k.startswith("contradicts")]


def test_a_wrong_hand_decision_shows_as_a_contradiction(tmp_path):
    store, uuid = _shifted_series(tmp_path)
    _accept_all(store, uuid)
    with store.read() as conn:
        rid = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='b3'").fetchone()[0]
    review.map_release(store, rid, [{"label": "120"}])  # you say something else
    result = backtest(store, uuid)
    assert result["stats"]["contradicts:offset"]["hand"] == 1
    assert result["examples"][0]["you_said"] == ["120"]


def test_next_chapter_rule_on_a_trusted_site(tmp_path):
    from mangarr.catalog.observations import SeriesRef, record
    from mangarr.catalog.store import CatalogStore
    from tests.test_catalog_reconcile import r, src

    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="N"), [
        src("a", [r(float(n), raw=str(n), ext=f"a{n}") for n in range(1, 16)]),
        src("b", [r(float(n), raw=str(n), ext=f"b{n}") for n in range(1, 16)]),
    ])
    _accept_all(store, uuid)
    stats = backtest(store, uuid)["stats"]
    # each site's latest chapter (15), judged as if new and only on that site
    assert stats["agrees:next"]["bulk"] == 2


def test_shadow_records_new_chapters_and_scores_your_decisions(tmp_path):
    from mangarr.catalog.observations import SeriesRef, record
    from mangarr.catalog.store import CatalogStore
    from mangarr.catalog.verify import shadow_report
    from tests.test_catalog_reconcile import r, src

    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    lists = lambda last_a, last_b: [  # noqa: E731
        src("a", [r(float(n), raw=str(n), ext=f"a{n}") for n in range(1, last_a + 1)]),
        src("b", [r(float(n), raw=str(n), ext=f"b{n}") for n in range(1, last_b + 1)]),
    ]
    uuid = record(store, SeriesRef(1, title="N"), lists(12, 12))
    report = shadow_report(store)
    assert report["rules"]["agree"]["waiting"] == 24  # nothing decided yet: all would be confirmed
    _accept_all(store, uuid)
    assert shadow_report(store)["rules"]["agree"]["agreed"] == 24
    # a new chapter appears on site a only: the "next" rule would confirm it
    record(store, SeriesRef(1, catalog_uuid=uuid, title="N"), lists(13, 12))
    report = shadow_report(store)
    assert report["rules"]["next"]["waiting"] == 1 and report["recent"][0]["chapter"] == "13"
    # you say it's something else: a contradiction
    with store.read() as conn:
        rid = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='a13'").fetchone()[0]
    review.reject_release(store, rid)
    report = shadow_report(store)
    assert report["rules"]["next"]["contradicted"] == 1 and report["contradicted"][0]["you_said"] == "rejected"


def test_switched_on_sites_agree_confirms_by_itself_and_off_undoes_it(tmp_path):
    from mangarr.catalog import verify
    from mangarr.catalog.acquisition import build_plan
    from mangarr.catalog.observations import SeriesRef, record
    from mangarr.catalog.reconcile import propose
    from mangarr.catalog.store import CatalogStore
    from tests.test_catalog_reconcile import r, src

    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="A"), [
        src("a", [r(float(n), raw=str(n), ext=f"a{n}") for n in range(1, 6)]),
        src("b", [r(float(n), raw=str(n), ext=f"b{n}") for n in range(1, 6)])])
    assert not build_plan(store, uuid).chapters
    verify.set_auto(store, True)
    with store.write() as conn:
        propose(conn, uuid)
    plan = build_plan(store, uuid)
    assert sorted(plan.chapters, key=float) == ["1", "2", "3", "4", "5"]
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "agree"]
    assert verify.auto_confirmed(store)[0]["count"] == 10
    assert verify.set_auto(store, False) == 10
    assert not build_plan(store, uuid).chapters
    verify.set_auto(store, True)
    assert verify.leave_out(store, uuid) == 0  # nothing confirmed yet since switching back on
    with store.write() as conn:
        propose(conn, uuid)
    assert not build_plan(store, uuid).chapters  # left out: not confirmed again
