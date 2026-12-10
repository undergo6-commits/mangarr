"""Fork: catalog manual decisions — bulk patterns, single releases, identity."""

from __future__ import annotations

from tests.test_catalog_reconcile import auto_split  # noqa: F401 (fixture)

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mangarr.catalog import queries, review
from mangarr.catalog.observations import SeriesRef, record
from mangarr.catalog.store import CatalogStore
from tests.test_catalog_reconcile import TITLES, cells_by_row, r, src

LATER = datetime.now(timezone.utc) + timedelta(days=15)  # past the wait for a second source


def store_with_offset(tmp_path: Path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    reference = [r(100.0 + i, raw=str(100 + i), title=t, ext=f"md{i}") for i, t in enumerate(TITLES)]
    shifted = [r(101.0 + i, f"Ep. {101 + i} - {t}", ext=f"s{i}") for i, t in enumerate(TITLES)]
    lists = [src("mangadex", reference), src("suwa-1", shifted)]
    uuid = record(store, SeriesRef(1, title="A"), lists)
    return store, uuid, lists


def release_id(store, ext):
    with store.read() as conn:
        return conn.execute("SELECT id FROM catalog_releases WHERE external_release_id=?", (ext,)).fetchone()[0]


def test_patterns_group_an_offset_into_one_decision(tmp_path):
    store, uuid, _ = store_with_offset(tmp_path)
    pats = {p["kind"]: p for p in review.patterns(store, uuid)}
    assert pats["offset"]["count"] == len(TITLES)
    assert "1 higher" in pats["offset"]["sentence"]
    assert "“Ep. 101 - The Duel” is chapter 100" in pats["offset"]["sentence"]


def test_accepting_a_pattern_confirms_and_survives_refresh(tmp_path):
    store, uuid, lists = store_with_offset(tmp_path)
    key = next(p["key"] for p in review.patterns(store, uuid) if p["kind"] == "offset")
    result = review.decide_pattern(store, uuid, key, accept=True, expected_count=len(TITLES))
    assert result == {"decided": len(TITLES), "state": "confirmed"}
    record(store, SeriesRef(1, catalog_uuid=uuid, title="A"), lists)  # automation runs again
    matrix = queries.series_matrix(store, uuid)
    cells = [c for row in matrix["rows"] for items in row["cells"].values() for c in items
             if c["raw_name"]]
    assert {(c["state"], c["decided_by"]) for c in cells} == {("confirmed", "manual")}
    assert all(p["kind"] != "offset" for p in review.patterns(store, uuid))
    assert review.history(store, uuid)[0]["action"] == "accept"


def test_stale_review_is_refused(tmp_path):
    store, uuid, _ = store_with_offset(tmp_path)
    key = next(p["key"] for p in review.patterns(store, uuid) if p["kind"] == "offset")
    with pytest.raises(review.ReviewError, match="changed"):
        review.decide_pattern(store, uuid, key, accept=True, expected_count=3)


def test_rejecting_a_pattern_keeps_automation_away(tmp_path):
    store, uuid, lists = store_with_offset(tmp_path)
    key = next(p["key"] for p in review.patterns(store, uuid) if p["kind"] == "offset")
    review.decide_pattern(store, uuid, key, accept=False)
    record(store, SeriesRef(1, catalog_uuid=uuid, title="A"), lists)
    matrix = queries.series_matrix(store, uuid)
    assert len(matrix["rejected"]) == len(TITLES)
    assert "suwa-1" not in {p for row in cells_by_row(matrix).values() for p in row}


def test_map_reject_and_clear_one_release(tmp_path):
    store, uuid, lists = store_with_offset(tmp_path)
    rid = release_id(store, "s0")
    review.map_release(store, rid, [{"label": "3", "part": 1, "relation": "split_part"}], "checked pages")
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert rows["3"]["suwa-1"] == [("Ep. 101 - The Duel", 1)]
    review.reject_release(store, rid)
    assert "3" not in cells_by_row(queries.series_matrix(store, uuid))
    review.clear_release(store, rid)  # automation proposes again
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert rows["100"]["suwa-1"] == [("Ep. 101 - The Duel", None)]
    actions = [h["action"] for h in review.history(store, uuid)]
    assert actions[:3] == ["clear", "reject", "map"]


def test_bad_targets_are_refused(tmp_path):
    store, uuid, _ = store_with_offset(tmp_path)
    rid = release_id(store, "s0")
    with pytest.raises(review.ReviewError):
        review.map_release(store, rid, [{"label": "abc"}])
    with pytest.raises(review.ReviewError):
        review.map_release(store, rid, [{"label": "3", "relation": "split_part"}])
    with pytest.raises(review.ReviewError):
        review.map_release(store, rid, [{"label": "3"}, {"label": "4"}])  # must be combined


def test_fix_match_becomes_manual_identity_and_rejects_the_old_entry(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="Parasite", mangaupdates_id=111), [])
    review.record_identity(store, SeriesRef(1, catalog_uuid=uuid, title="Parasite", mangaupdates_id=222),
                           "mangaupdates", "222", replaced={"mangaupdates": 111, "anilist": None})
    with store.read() as conn:
        ids = {(n, v): ver for n, v, ver in conn.execute(
            "SELECT namespace, external_id, verification FROM catalog_external_ids")}
        state = conn.execute("SELECT identity_state FROM catalog_series").fetchone()[0]
    assert ids == {("mangaupdates", "222"): "manual", ("mangaupdates", "111"): "rejected"}
    assert state == "manual"
    # a later refresh still carrying the old id never brings it back as the match
    other = record(store, SeriesRef(9, title="Other", mangaupdates_id=111), [])
    assert other != uuid


def test_agreeing_sources_are_one_question_and_lonely_chapters_are_asked_about(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    lists = [src(k, [r(float(n), raw=str(n), ext=f"{k}{n}") for n in (1, 2, 3)]) for k in ("a", "b", "c")]
    lists[2].releases.append(r(2.5, "Chapter 2.5", ext="c25"))
    uuid = record(store, SeriesRef(1, title="A"), lists)
    # a chapter only one source lists first waits for a second source
    assert [i["kind"] for i in review.attention(store, uuid)] == ["agree"]
    # after two weeks it's asked about, unless you already have it
    assert [i["kind"] for i in review.attention(store, uuid, now=LATER, owned={"2.5"})] == ["agree"]
    items = review.attention(store, uuid, now=LATER, owned={"1"})
    kinds = [i["kind"] for i in items]
    assert kinds == ["agree", "lonely"]
    assert "3 sources agree on 3 chapters" in items[0]["sentence"]
    assert "Only c lists chapter 2.5" in items[1]["sentence"]
    review.decide_pattern(store, uuid, review.AGREE_KEY, accept=True, expected_count=items[0]["count"])
    review.reject_release(store, items[1]["release_id"])  # "Ignore"
    assert review.attention(store, uuid, now=LATER) == []


def test_kept_lonely_chapter_stops_asking(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    lists = [src(k, [r(1.0, raw="1", ext=f"{k}1")]) for k in ("a", "b", "c")]
    lists[0].releases.append(r(1.5, "Chapter 1.5", ext="a15"))
    uuid = record(store, SeriesRef(1, title="A"), lists)
    lonely = next(i for i in review.attention(store, uuid, now=LATER) if i["kind"] == "lonely")
    review.map_release(store, lonely["release_id"], [{"label": lonely["label"]}])  # "Keep"
    assert all(i["kind"] != "lonely" for i in review.attention(store, uuid, now=LATER))



def test_whole_copies_are_one_question_per_source(tmp_path, auto_split):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="W"), [
        src("splitter", [r(n + p / 10, raw=f"{n}.{p}", ext=f"s{n}{p}") for n in (1, 2, 3) for p in (1, 2)]),
        src("whole", [r(float(n), raw=str(n), ext=f"w{n}") for n in (1, 2, 3)]),
    ])
    items = review.attention(store, uuid)
    whole = [i for i in items if i["kind"] == "whole_or_part"]
    assert len(whole) == 1 and whole[0]["count"] == 3 and whole[0]["chapters"] == 3
    assert not [i for i in items if i["kind"] == "unplaced"]
    # "Not sure — decide later": still listed, marked put off
    review.set_deferred(store, uuid, whole[0]["key"], True)
    assert next(i for i in review.attention(store, uuid) if i["kind"] == "whole_or_part")["deferred"]
    review.set_deferred(store, uuid, whole[0]["key"], False)
    review.decide_pattern(store, uuid, whole[0]["key"], accept=True, expected_count=3)
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "whole_or_part"]
    with store.read() as conn:
        rel = {row[0] for row in conn.execute(
            "SELECT m.relation FROM catalog_mappings m JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE r.external_release_id LIKE 'w%' AND m.state='confirmed' AND m.decided_by='manual'")}
    assert rel == {"exact"}


def test_whole_copies_can_be_part_one(tmp_path, auto_split):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="W"), [
        src("splitter", [r(n + p / 10, raw=f"{n}.{p}", ext=f"s{n}{p}") for n in (1, 2) for p in (1, 2)]),
        src("whole", [r(float(n), raw=str(n), ext=f"w{n}") for n in (1, 2)]),
    ])
    key = next(i["key"] for i in review.attention(store, uuid) if i["kind"] == "whole_or_part")
    with pytest.raises(review.ReviewError):
        review.decide_pattern(store, uuid, key, accept=False, expected_count=5)
    review.decide_pattern(store, uuid, key, accept=False)
    with store.read() as conn:
        parts = {(row[0], row[1]) for row in conn.execute(
            "SELECT m.relation, m.part_index FROM catalog_mappings m JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE r.external_release_id LIKE 'w%'")}
    assert parts == {("split_part", 1)}


def test_whole_question_is_one_per_series_and_unclear_parts_are_set_aside(tmp_path, auto_split):
    from mangarr.catalog.readiness import readiness, record_collection

    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="W", mangaupdates_id=5), [
        src("three", [r(5 + p / 10, raw=f"5.{p}", ext=f"t{p}") for p in (1, 2, 3)]),
        src("two", [r(5 + p / 10, raw=f"5.{p}", ext=f"o{p}") for p in (1, 2)]),
        src("wholeA", [r(5.0, raw="5", ext="wa")]),
        src("wholeB", [r(5.0, raw="5", ext="wb")]),
    ])
    items = review.attention(store, uuid)
    whole = [i for i in items if i["kind"] == "whole_or_part"]
    assert len(whole) == 1 and whole[0]["key"] == "whole|all" and whole[0]["sites"] == 2
    unclear = [i for i in items if i["kind"] == "unplaced"]
    assert unclear and all(i["set_aside"] for i in unclear)  # chapter 5 is available whole
    record_collection(store, uuid, "complete", 4, 4)
    state = readiness(store, uuid)
    assert state["set_aside"] == len(unclear) and state["whole"]["key"] == "whole|all"
    assert state["split"]["chapters"] == 1
    # answering for every site at once
    review.decide_pattern(store, uuid, "whole|all", accept=True, expected_count=2)
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "whole_or_part"]


def _shifted_series(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    a = src("a", [r(100.0 + i, t, raw=str(100 + i), ext=f"a{i}") for i, t in enumerate(TITLES)])
    b = src("b", [r(101.0 + i, f"Ep. {101 + i} - {t}", ext=f"b{i}") for i, t in enumerate(TITLES)])
    return store, record(store, SeriesRef(1, title="S"), [a, b])


def _b_labels(store):
    with store.read() as conn:
        return {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT r.external_release_id, c.label, m.relation FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE r.external_release_id LIKE 'b%'")}


def test_confirming_agreement_first_keeps_the_different_numbering(tmp_path):
    store, uuid = _shifted_series(tmp_path)
    agree = next(i for i in review.attention(store, uuid) if i["kind"] == "agree")
    review.decide_pattern(store, uuid, agree["key"], True, agree["count"])
    # site b still numbers one higher: its "Ep. 101" is chapter 100, not 101
    kinds = [i["kind"] for i in review.attention(store, uuid)]
    assert kinds == ["offset"]
    assert _b_labels(store)["b0"] == ("100", "offset")


def test_repair_finds_and_undoes_plain_number_confirmations(tmp_path):
    from mangarr.catalog import repair

    store, uuid = _shifted_series(tmp_path)
    # as the old rules left it: b confirmed by plain number
    with store.write() as conn:
        a_ids = [row[0] for row in conn.execute(
            "SELECT id FROM catalog_releases WHERE external_release_id LIKE 'a%'")]
    for rid in a_ids:
        review.map_release(store, rid, [{"label": str(100 + a_ids.index(rid))}])
    with store.write() as conn:
        conn.execute("UPDATE catalog_mappings SET method='label-agreement' WHERE decided_by='manual'")
        for i in range(8):
            rid = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id=?", (f"b{i}",)).fetchone()[0]
            cid = conn.execute("SELECT uuid FROM catalog_chapters WHERE label=?", (str(101 + i),)).fetchone()
            if cid is None:
                continue
            conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (rid,))
            conn.execute(
                "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, state, method, evidence,"
                " decided_by, created_at, updated_at) VALUES (?, ?, 'exact', 'confirmed', 'number-agreement',"
                " '{}', 'manual', 'x', 'x')", (rid, cid[0]))
    found = repair.offset_conflicts(store, uuid)
    assert found and all(int(f["confirmed_as"]) == int(f["should_be"]) + 1 for f in found)
    assert repair.undo_offset_conflicts(store, uuid) == len(found)
    assert repair.offset_conflicts(store, uuid) == []
    assert "offset" in [i["kind"] for i in review.attention(store, uuid)]


def test_undo_a_sites_agree_confirmation(tmp_path):
    from mangarr.catalog import repair

    store, uuid = _shifted_series(tmp_path)
    agree = next(i for i in review.attention(store, uuid) if i["kind"] == "agree")
    review.decide_pattern(store, uuid, agree["key"], True, agree["count"])
    assert "agree" not in [i["kind"] for i in review.attention(store, uuid)]
    assert repair.undo_pattern_confirmations(store, uuid) == agree["count"]
    kinds = [i["kind"] for i in review.attention(store, uuid)]
    assert "agree" in kinds and "offset" in kinds
    assert repair.undo_pattern_confirmations(store, uuid) == 0  # already undone
