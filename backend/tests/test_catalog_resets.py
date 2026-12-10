"""Fork (2026-12-10): sites that restart their numbering each season."""

from __future__ import annotations

from mangarr.catalog import review
from mangarr.catalog.observations import SeriesRef, record
from mangarr.catalog.resets import season_of
from mangarr.catalog.store import CatalogStore
from tests.test_catalog_reconcile import r, src


def _series(tmp_path, b_names):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    a = [r(float(n), f"Chapter {n}", ext=f"a{n}") for n in range(1, 6)]
    a += [r(float(n), f"Season 2 Chapter {n}", ext=f"a2-{n}") for n in range(1, 4)]
    b = [r(float(n), name, ext=f"b{n}") for n, name in b_names]
    return store, record(store, SeriesRef(1, title="R"), [src("a", a), src("b", b)])


def _labels(store, prefix):
    with store.read() as conn:
        return {row[0]: row[1] for row in conn.execute(
            "SELECT r.external_release_id, c.label FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid JOIN catalog_releases r ON r.id=m.release_id"
            " WHERE r.external_release_id LIKE ? AND m.state='confirmed'", (prefix + "%",))}


def test_season_markers():
    assert season_of("Season 2 Chapter 1") == 2
    assert season_of("[S3] Ch. 4") == 3
    assert season_of("Chapter 12", "The Saga") is None


def test_a_restart_is_asked_and_numbered_continuously(tmp_path):
    store, uuid = _series(tmp_path, [(n, f"Chapter {n}") for n in range(1, 9)])
    item = next(i for i in review.attention(store, uuid) if i["kind"] == "reset")
    assert item["count"] == 3 and "become 6–8" in item["sentence"]
    review.decide_pattern(store, uuid, item["key"], True, item["count"])
    assert _labels(store, "a2-") == {"a2-1": "6", "a2-2": "7", "a2-3": "8"}
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "reset"]


def test_declining_keeps_the_site_numbers_and_stops_asking(tmp_path):
    store, uuid = _series(tmp_path, [(n, f"Chapter {n}") for n in range(1, 9)])
    item = next(i for i in review.attention(store, uuid) if i["kind"] == "reset")
    review.decide_pattern(store, uuid, item["key"], False)
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "reset"]
    assert "a2-1" not in _labels(store, "a2-")


def test_continuous_season_numbering_is_not_a_reset(tmp_path):
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    a = [r(float(n), f"Chapter {n}", ext=f"a{n}") for n in range(1, 6)]
    a += [r(float(n), f"Season 2 Chapter {n}", ext=f"a2-{n}") for n in range(6, 9)]
    uuid = record(store, SeriesRef(1, title="C"), [src("a", a)])
    assert not [i for i in review.attention(store, uuid) if i["kind"] == "reset"]
