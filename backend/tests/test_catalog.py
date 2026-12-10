"""Fork: Mangarr Catalog (catalog/): storage, observations, proposals, MangaBaka.

These use only the standard library and temporary files: the catalog never
touches the operational database or the library.
"""

from __future__ import annotations

import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

from mangarr.catalog import mangabaka, observations as obs_mod, queries
from mangarr.catalog.labels import label_from_number, normalize_label, sort_key, title_key
from mangarr.catalog.observations import (
    CACHED, COMPLETE, FAILED, PARTIAL, ProviderObs, ReleaseObs, SeriesRef, record,
)
from mangarr.catalog.store import MIGRATIONS, CatalogStore


# ------------------------------------------------------------------ helpers

def make_store(tmp_path: Path) -> CatalogStore:
    store = CatalogStore(tmp_path / "catalog" / "catalog.db", wal=True)
    store.ensure_schema()
    return store


def rel(number, ext=None, raw=None, title="", group=""):
    return ReleaseObs(external_release_id=ext or f"r{number}", parsed_number=number,
                      raw_label=raw, title=title, group_name=group)


def source(key, releases, outcome=COMPLETE, ext_series="s1"):
    return ProviderObs(provider_key=key, external_series_id=ext_series, outcome=outcome,
                       display_name=key.title(), releases=releases)


def rows(store, series_uuid, **kw):
    return queries.series_matrix(store, series_uuid, **kw)


def count(store, table):
    with store.read() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ------------------------------------------------------------------- labels

def test_labels_keep_text_distinctions():
    assert label_from_number(45.0) == "45"
    assert label_from_number(1.1) == "1.1"
    assert label_from_number(None) is None
    assert normalize_label("045") == "45"
    assert normalize_label("1.10") == "1.10"
    assert normalize_label("12.0") == "12"
    assert normalize_label("Extra") is None
    assert normalize_label(None) is None


def test_sort_key_orders_parts():
    labels = ["2", "1.10", "1.2", "1", "1.9", "1.1", "1.11"]
    assert sorted(labels, key=sort_key) == ["1", "1.1", "1.2", "1.9", "1.10", "1.11", "2"]
    assert sort_key("1.1") != sort_key("1.10")
    assert sort_key("1.5") != sort_key("1.05")


def test_title_key_ignores_case_accents_punctuation():
    assert title_key("Shangri-La Frontier") == title_key("shangri la  FRONTIER")
    assert title_key("Pokémon") == title_key("pokemon")
    assert title_key("다이스") == "다이스"


# -------------------------------------------------------------------- store

def test_schema_migrates_once_and_reopens(tmp_path):
    store = make_store(tmp_path)
    assert store.ensure_schema() == len(MIGRATIONS)
    again = CatalogStore(store.path)
    assert again.ensure_schema() == len(MIGRATIONS)
    with again.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        namespaces = conn.execute("SELECT COUNT(*) FROM meta WHERE key='install_namespace'").fetchone()[0]
    assert namespaces == 1


def test_newer_schema_is_refused(tmp_path):
    store = make_store(tmp_path)
    conn = sqlite3.connect(store.path)
    conn.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
    conn.close()
    with pytest.raises(RuntimeError):
        CatalogStore(store.path).ensure_schema()


def test_backup_copy_is_consistent(tmp_path):
    store = make_store(tmp_path)
    record(store, SeriesRef(1, title="A"), [source("mangadex", [rel(1.0, raw="1")])])
    dest = tmp_path / "backup.db"
    store.backup_to(dest)
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT COUNT(*) FROM catalog_releases").fetchone()[0] == 1
    conn.close()


# ----------------------------------------------------------------- identity

def test_series_identity_is_idempotent_without_link(tmp_path):
    """A failed link write is retried with catalog_uuid still empty: the
    same catalog series must come back, not a duplicate."""
    store = make_store(tmp_path)
    ref = SeriesRef(7, title="Dice")
    first = record(store, ref, [])
    second = record(store, ref, [])
    assert first == second
    assert count(store, "catalog_series") == 1


def test_external_id_finds_existing_series(tmp_path):
    store = make_store(tmp_path)
    first = record(store, SeriesRef(1, title="Dice", mangaupdates_id=55), [])
    # same work added again under another local id (e.g. after a re-add)
    second = record(store, SeriesRef(2, title="DICE", mangaupdates_id=55), [])
    assert first == second


def test_ambiguous_external_id_does_not_merge(tmp_path):
    store = make_store(tmp_path)
    a = record(store, SeriesRef(1, title="A", catalog_uuid=None), [])
    b = record(store, SeriesRef(2, title="B"), [])
    with store.write() as conn:
        for uuid in (a, b):
            conn.execute("INSERT INTO catalog_external_ids VALUES (?, 'anilist', '9', 'auto', '', 'x', 'x')",
                         (uuid,))
    c = record(store, SeriesRef(3, title="C", anilist_id=9), [])
    assert c not in (a, b)


def test_fixed_match_replaces_automatic_id_but_not_manual(tmp_path):
    store = make_store(tmp_path)
    uuid = record(store, SeriesRef(1, title="A", mangaupdates_id=10), [])
    with store.write() as conn:
        conn.execute("INSERT INTO catalog_external_ids VALUES (?, 'anilist', '5', 'manual', '', 'x', 'x')",
                     (uuid,))
    record(store, SeriesRef(1, catalog_uuid=uuid, title="A", mangaupdates_id=11, anilist_id=6), [])
    with store.read() as conn:
        ids = {(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT namespace, external_id, verification FROM catalog_external_ids")}
    assert ("mangaupdates", "10", "auto") not in ids
    assert ("mangaupdates", "11", "auto") in ids
    assert ("anilist", "5", "manual") in ids


def test_redirect_is_followed(tmp_path):
    store = make_store(tmp_path)
    old = record(store, SeriesRef(1, title="Old"), [])
    new = record(store, SeriesRef(2, title="New"), [])
    with store.write() as conn:
        conn.execute("INSERT INTO catalog_redirects VALUES (?, ?, 'merged', 'x')", (old, new))
    assert record(store, SeriesRef(1, catalog_uuid=old, title="Old"), []) == new


# ------------------------------------------------------------- observations

def test_recording_twice_is_idempotent(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    lists = [source("mangadex", [rel(1.0, raw="1"), rel(2.0, raw="2")]),
             source("suwa-1", [rel(1.0, ext="a"), rel(2.0, ext="b")])]
    uuid = record(store, ref, lists)
    with store.read() as conn:
        before = conn.execute("SELECT id, revision FROM catalog_releases ORDER BY id").fetchall()
        mappings = conn.execute("SELECT id, revision FROM catalog_mappings ORDER BY id").fetchall()
    record(store, SeriesRef(1, catalog_uuid=uuid, title="A"), lists)
    with store.read() as conn:
        assert conn.execute("SELECT id, revision FROM catalog_releases ORDER BY id").fetchall() == before
        assert conn.execute("SELECT id, revision FROM catalog_mappings ORDER BY id").fetchall() == mappings
    assert count(store, "catalog_chapters") == 2


def test_missing_raw_label_stays_null(tmp_path):
    store = make_store(tmp_path)
    record(store, SeriesRef(1, title="A"), [source("suwa-1", [rel(3.0)])])
    with store.read() as conn:
        assert conn.execute("SELECT raw_label FROM catalog_releases").fetchone()[0] is None


def test_raw_label_is_not_erased_by_a_later_list_without_it(tmp_path):
    store = make_store(tmp_path)
    record(store, SeriesRef(1, title="A"), [source("mangadex", [rel(1.0, ext="x", raw="1")])])
    record(store, SeriesRef(1, title="A"), [source("mangadex", [rel(1.0, ext="x", raw=None)])])
    with store.read() as conn:
        assert conn.execute("SELECT raw_label FROM catalog_releases").fetchone()[0] == "1"


def test_one_point_ten_is_not_one_point_one(tmp_path):
    """MangaDex writes 1.1 and 1.10 as different chapters; Suwayomi only has
    the float 1.1, which could be either: it must stay unresolved."""
    store = make_store(tmp_path)
    uuid = record(store, SeriesRef(1, title="A"), [
        source("mangadex", [rel(1.1, ext="m1", raw="1.1"), rel(1.1, ext="m10", raw="1.10")]),
        source("suwa-1", [rel(1.1, ext="s1")]),
    ])
    matrix = rows(store, uuid)
    assert [r["label"] for r in matrix["rows"]] == ["1.1", "1.10"]
    assert len(matrix["unresolved"]) == 1
    assert matrix["unresolved"][0]["provider_key"] == "suwa-1"
    assert "1.10" in matrix["unresolved"][0]["reason"]


def test_partial_and_failed_answers_never_erase_releases(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    record(store, ref, [source("mangadex", [rel(1.0, raw="1"), rel(2.0, raw="2")])])
    record(store, ref, [source("mangadex", [rel(1.0, raw="1")], outcome=PARTIAL)])
    record(store, ref, [source("mangadex", [], outcome=FAILED)])
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM catalog_releases WHERE listed=1").fetchone()[0] == 2
        outcomes = [r[0] for r in conn.execute(
            "SELECT outcome FROM catalog_observations ORDER BY id")]
    assert outcomes == [COMPLETE, PARTIAL, FAILED]


def test_complete_list_marks_missing_release_unlisted_but_keeps_it(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    uuid = record(store, ref, [source("mangadex", [rel(1.0, raw="1"), rel(2.0, raw="2")])])
    record(store, ref, [source("mangadex", [rel(1.0, raw="1")], outcome=CACHED)])
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM catalog_releases").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM catalog_releases WHERE listed=0").fetchone()[0] == 1
    # its mapping is kept as history, shown as not listed
    cells = [c for r in rows(store, uuid)["rows"] for items in r["cells"].values() for c in items]
    assert any(not c["listed"] for c in cells)


def test_sources_with_different_numbering_get_separate_rows(tmp_path):
    """Batch 1a never guesses offsets: Ep. 101 and Chapter 100 stay apart
    until a reviewed offset says otherwise."""
    store = make_store(tmp_path)
    uuid = record(store, SeriesRef(1, title="A"), [
        source("mangadex", [rel(100.0, raw="100", title="The Duel")]),
        source("suwa-1", [rel(101.0, ext="x", title="Ep. 101 - The Duel")]),
    ])
    matrix = rows(store, uuid)
    assert [r["label"] for r in matrix["rows"]] == ["100", "101"]
    assert all(r["gap"] for r in matrix["rows"])
    assert rows(store, uuid, row_filter="gaps")["total_rows"] == 2


def test_manual_mapping_is_never_changed_by_automation(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    uuid = record(store, ref, [source("suwa-1", [rel(101.0, ext="x")]),
                               source("mangadex", [rel(100.0, raw="100")])])
    with store.write() as conn:
        release_id = conn.execute("SELECT id FROM catalog_releases WHERE external_release_id='x'").fetchone()[0]
        target = conn.execute("SELECT uuid FROM catalog_chapters WHERE label='100'").fetchone()[0]
        conn.execute("DELETE FROM catalog_mappings WHERE release_id=?", (release_id,))
        conn.execute(
            "INSERT INTO catalog_mappings (release_id, chapter_uuid, relation, state, method,"
            " decided_by, created_at, updated_at) VALUES (?, ?, 'offset', 'confirmed', 'manual',"
            " 'manual', 'x', 'x')", (release_id, target))
    record(store, ref, [source("suwa-1", [rel(101.0, ext="x")]),
                        source("mangadex", [rel(100.0, raw="100")])])
    with store.read() as conn:
        mapped = conn.execute(
            "SELECT c.label, m.state, m.decided_by FROM catalog_mappings m"
            " JOIN catalog_chapters c ON c.uuid=m.chapter_uuid WHERE m.release_id=?",
            (release_id,)).fetchall()
    assert [tuple(r) for r in mapped] == [("100", "confirmed", "manual")]
    assert "101" not in [r["label"] for r in rows(store, uuid)["rows"]]


def test_chapter_uuids_are_stable(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    uuid = record(store, ref, [source("mangadex", [rel(5.0, raw="5")])])
    first = rows(store, uuid)["rows"][0]["uuid"]
    record(store, ref, [source("mangadex", [rel(5.0, raw="5"), rel(6.0, raw="6")])])
    assert rows(store, uuid)["rows"][0]["uuid"] == first


def test_classification_is_basic_and_conservative():
    assert obs_mod.classify("12", ["Chapter 12"])[0] == "main"
    assert obs_mod.classify("12.5", ["Chapter 12.5"])[0] == "unknown"  # decimal alone proves nothing
    assert obs_mod.classify("0", ["Prologue"])[0] == "prologue_epilogue"
    assert obs_mod.classify("40.5", ["Side Story: Beach"])[0] == "extra"
    assert obs_mod.classify("41", ["Hiatus Notice"])[0] == "non_story"


def test_status_counts(tmp_path):
    store = make_store(tmp_path)
    record(store, SeriesRef(1, title="A"), [source("mangadex", [rel(1.0, raw="1")])])
    data = queries.status(store)
    assert data["series"] == 1 and data["releases"] == 1 and data["releases_with_raw_label"] == 1


# ---------------------------------------------------------------- MangaBaka

DICE = {
    "id": 1, "title": "DICE", "type": "manhwa", "year": 2013, "state": "active",
    "status": "completed", "native_title": "다이스", "romanized_title": "DICE",
    "titles": json.dumps([
        {"note": None, "title": "DICE", "traits": ["official"], "language": "en", "is_primary": True},
        {"note": None, "title": "다이스", "traits": ["native"], "language": "ko", "is_primary": False},
        {"note": None, "title": "Dice: The Cube That Changes Everything", "traits": [],
         "language": "en", "is_primary": False},
    ]),
    "secondary_titles_ja-ro": json.dumps([{"note": None, "type": "unknown", "title": "Dice (YUN Hyunseok)"}]),
    "source_anilist_id": 85208, "source_manga_updates_id": "rlpe3ta",
    "source_my_anime_list_id": 147443, "source_anime_planet_id": "dice-the-cube-that-changes-everything",
    "source_kitsu_id": 35879, "source_shikimori_id": 147443, "source_anime_news_network_id": None,
    "total_chapters": "388", "final_chapter": None, "final_volume": None, "merged_with": None,
    "publishers": json.dumps([{"id": 4874, "name": "WEBTOON", "type": "English", "language": "en"}]),
}
OTHER_DICE = {**DICE, "id": 2, "title": "Dice", "titles": "[]", "source_manga_updates_id": "abc",
              "source_anilist_id": 1, "secondary_titles_ja-ro": None, "native_title": None}
MERGED = {**DICE, "id": 3, "state": "merged", "merged_with": "1", "source_manga_updates_id": "zz",
          "title": "Dice (old)", "titles": "[]"}


def make_dump(path: Path, records=(DICE, OTHER_DICE, MERGED), columns=None) -> Path:
    columns = columns or list(DICE)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE series (" + ", ".join(
        f'"{c}" INTEGER PRIMARY KEY' if c == "id" else f'"{c}"' for c in columns) + ")")
    for rec in records:
        conn.execute(f"INSERT INTO series ({', '.join(chr(34) + c + chr(34) for c in columns)})"
                     f" VALUES ({', '.join('?' for _ in columns)})", [rec.get(c) for c in columns])
    conn.commit()
    conn.close()
    return path


def test_mangaupdates_base36_matches_mangarr_integer():
    assert mangabaka.normalize_external_id("mangaupdates", "rlpe3ta") == str(mangabaka.from_base36("rlpe3ta"))
    assert mangabaka.normalize_external_id("mangaupdates", mangabaka.from_base36("rlpe3ta")) == \
        mangabaka.normalize_external_id("mangaupdates", "rlpe3ta")
    assert mangabaka.normalize_external_id("animeplanet", "dice-x") == "dice-x"


def test_import_builds_separate_index_and_leaves_snapshot_untouched(tmp_path):
    catalog_dir = tmp_path / "catalog"
    manual = mangabaka.manual_folder(catalog_dir)
    manual.mkdir(parents=True)
    dump = make_dump(manual / "series.sqlite")
    before = dump.read_bytes()
    prepared = mangabaka.stage_and_publish(dump, catalog_dir, expected_sha1=None, source="test")
    assert prepared.series_rows == 3
    assert dump.read_bytes() == before  # the file you placed is not modified
    conn = sqlite3.connect(catalog_dir / mangabaka.SNAPSHOT_NAME)
    assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")] == ["series"]
    conn.close()

    reader = mangabaka.SnapshotReader(catalog_dir / mangabaka.SNAPSHOT_NAME,
                                      catalog_dir / mangabaka.INDEX_NAME)
    mu = mangabaka.from_base36("rlpe3ta")
    assert reader.ids_for("mangaupdates", mu) == [1]
    assert reader.ids_for("animeplanet", "dice-the-cube-that-changes-everything") == [1, 2, 3]
    # every record called "Dice" is returned: same title, different series
    assert {r["series_id"] for r in reader.search_title("dice")} == {1, 2, 3}
    assert {r["series_id"] for r in reader.search_title("Dice (YUN Hyunseok)")} == {1, 3}
    korean = reader.search_title("다이스")
    assert korean and korean[0]["language"] == "ko"
    record_ = reader.record(1)
    assert record_["source"]["manga_updates"]["id"] == "rlpe3ta"
    assert record_["source"]["anilist"]["id"] == 85208
    assert record_["publishers"][0]["name"] == "WEBTOON"
    titles = [t["title"] for t in record_["secondary_titles"]["titles"]]
    assert "Dice: The Cube That Changes Everything" in titles
    assert reader.record(3)["id"] == 1  # merged record follows merged_with


def test_record_works_with_catalog_identity_summary(tmp_path):
    pytest.importorskip("httpx")
    from mangarr import catalog_identity

    catalog_dir = tmp_path / "catalog"
    dump = make_dump(tmp_path / "series.sqlite")
    mangabaka.stage_and_publish(dump, catalog_dir, expected_sha1=None, source="test")
    reader = mangabaka.SnapshotReader(catalog_dir / mangabaka.SNAPSHOT_NAME,
                                      catalog_dir / mangabaka.INDEX_NAME)
    summary = catalog_identity.record_summary(reader.record(1))
    assert summary["mangaupdates_id"] == mangabaka.from_base36("rlpe3ta")
    assert summary["anilist_id"] == 85208
    assert "Dice: The Cube That Changes Everything" in summary["titles"]


def test_unexpected_schema_keeps_previous_snapshot(tmp_path):
    catalog_dir = tmp_path / "catalog"
    good = make_dump(tmp_path / "good.sqlite")
    mangabaka.stage_and_publish(good, catalog_dir, expected_sha1=None, source="good")
    columns = [c for c in DICE if c != "source_manga_updates_id"]
    bad = make_dump(tmp_path / "bad.sqlite", columns=columns)
    with pytest.raises(mangabaka.SnapshotError, match="MangaUpdates"):
        mangabaka.stage_and_publish(bad, catalog_dir, expected_sha1=None, source="bad")
    reader = mangabaka.SnapshotReader(catalog_dir / mangabaka.SNAPSHOT_NAME,
                                      catalog_dir / mangabaka.INDEX_NAME)
    assert reader.meta()["source"] == "good"
    assert not list((catalog_dir / "staging").glob("*.staged.sqlite"))


def test_corrupt_file_is_refused(tmp_path):
    catalog_dir = tmp_path / "catalog"
    junk = tmp_path / "series.sqlite"
    junk.write_bytes(b"not a database" * 100)
    with pytest.raises(mangabaka.SnapshotError):
        mangabaka.stage_and_publish(junk, catalog_dir, expected_sha1=None, source="junk")
    assert not (catalog_dir / mangabaka.SNAPSHOT_NAME).exists()


def test_checksum_mismatch_is_refused(tmp_path):
    catalog_dir = tmp_path / "catalog"
    dump = make_dump(tmp_path / "series.sqlite")
    with pytest.raises(mangabaka.SnapshotError, match="checksum"):
        mangabaka.stage_and_publish(dump, catalog_dir, expected_sha1="0" * 40, source="x")


def test_tar_gz_with_extra_members_is_refused(tmp_path):
    dump = make_dump(tmp_path / "series.sqlite")
    archive = tmp_path / "series.sqlite.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(dump, arcname="series.sqlite")
        tar.add(dump, arcname="other.sqlite")
    with pytest.raises(mangabaka.SnapshotError, match="one SQLite file"):
        mangabaka.extract_single_sqlite(archive, tmp_path / "out.sqlite")


def test_tar_gz_import(tmp_path):
    catalog_dir = tmp_path / "catalog"
    dump = make_dump(tmp_path / "series.sqlite")
    archive = tmp_path / "series.sqlite.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(dump, arcname="../../escape/series.sqlite")  # member path is never used
    expected = mangabaka.sha1_of(archive)
    prepared = mangabaka.stage_and_publish(archive, catalog_dir, expected_sha1=expected, source="t")
    assert prepared.series_rows == 3
    assert not (tmp_path / "escape").exists()


def test_reader_falls_back_when_index_does_not_match(tmp_path):
    catalog_dir = tmp_path / "catalog"
    mangabaka.stage_and_publish(make_dump(tmp_path / "a.sqlite"), catalog_dir,
                                expected_sha1=None, source="first")
    mangabaka.stage_and_publish(make_dump(tmp_path / "b.sqlite", records=(DICE,)), catalog_dir,
                                expected_sha1=None, source="second")
    # simulate a crash between the two renames: new index, other snapshot
    (catalog_dir / mangabaka.SNAPSHOT_NAME).write_bytes(b"x")
    reader = mangabaka.SnapshotReader(
        catalog_dir / mangabaka.SNAPSHOT_NAME, catalog_dir / mangabaka.INDEX_NAME,
        previous=(catalog_dir / mangabaka.PREVIOUS_SNAPSHOT, catalog_dir / mangabaka.PREVIOUS_INDEX))
    assert reader.meta()["source"] == "first"


def test_merged_with_forms():
    assert mangabaka.merged_target(None) is None
    assert mangabaka.merged_target("12") == 12
    assert mangabaka.merged_target(12) == 12
    assert mangabaka.merged_target('{"id": 12}') == 12
    assert mangabaka.merged_target("[12]") == 12
    assert mangabaka.merged_target("garbage") is None


def test_catalog_package_stays_independent():
    """The catalog may later move to its own service: it must not import
    Mangarr's operational code (models, jobs, download, library, sources)."""
    import ast

    folder = Path(mangabaka.__file__).parent
    forbidden = ("models", "jobs", "download", "library", "sources", "db", "settings_service")
    for path in folder.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level >= 2:
                assert (node.module or "").split(".")[0] not in forbidden, f"{path.name}: {node.module}"
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert not node.module.startswith("mangarr."), f"{path.name}: {node.module}"
