"""Fork: catalog reconciliation v2 — title parsing, offsets, splits, ranges."""

from __future__ import annotations

from pathlib import Path

import pytest

from mangarr.catalog import queries
from mangarr.catalog.observations import ProviderObs, ReleaseObs, SeriesRef, record
from mangarr.catalog.reconcile import part_like
from mangarr.catalog.store import CatalogStore
from mangarr.catalog.titles import parse


def make_store(tmp_path: Path) -> CatalogStore:
    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    return store


@pytest.fixture
def auto_split(monkeypatch):
    """The split rules, for libraries whose sites split chapters (off by default)."""
    from mangarr.catalog import reconcile

    monkeypatch.setattr(reconcile, "AUTO_SPLIT", True)


def r(number, name=None, raw=None, ext=None, title=""):
    return ReleaseObs(external_release_id=ext or f"{number}-{name or raw}", parsed_number=number,
                      raw_label=raw, raw_name=name, title=title)


def src(key, releases):
    return ProviderObs(provider_key=key, external_series_id="x", outcome="complete", releases=releases)


def cells_by_row(matrix):
    """{row label: {provider: [(source text, part)]}}"""
    names = {str(c["id"]): c["provider"] for c in matrix["columns"]}
    out = {}
    for row in matrix["rows"]:
        out[row["label"]] = {
            names[pid]: sorted(((c["raw_label"] or c["raw_name"]), c["part"]) for c in items)
            for pid, items in row["cells"].items()}
    return out


# -------------------------------------------------------------------- titles

def test_title_parser_reads_markers_and_numbers():
    p = parse("Chapter 3: Chapter 3.1: Roxanne (1)")
    assert (p.number, p.embedded, p.part, p.stem) == ("3", ["3.1"], 1, "roxanne")
    assert parse("Ch.003 - Roxanne Part 1").part == 1
    assert parse("Ep. 45 - Title").number == "45"
    assert parse("250. Cylrit's Sword").number == "250"
    assert parse("250. Cylrit's Sword").stem == "cylrit s sword"
    assert parse("Chapter 280 - 237").embedded == ["237"]
    assert parse("Ep. 235 (Season 3 Finale) (ch. 650)").embedded == ["650"]
    assert parse("Vol.21 Chapter 81").number == "81"
    p = parse("Chapters 10-12")
    assert (p.number, p.range_end) == ("10", "12")
    assert parse("Roxanne [2/2]").part == 2
    assert parse("Chapter 45").stem == ""  # nothing but numbering


def test_part_sequences():
    assert part_like(["3.1", "3.2"])
    assert part_like(["3", "3.1"])
    assert part_like(["3", "3.2"])
    assert not part_like(["3", "3.5"])        # .5 is not a part sequence
    assert not part_like(["1.1", "1.10"])     # part 1 and part 10? not complete
    assert not part_like(["3"])


# -------------------------------------------------------------------- splits

def harem(tmp_path):
    """The numbering seen for "A Harem in the Fantasy World Dungeon" ch. 3."""
    store = make_store(tmp_path)
    around = lambda key: [r(2.0, "Chapter 2", ext=f"{key}2"), r(4.0, "Chapter 4", ext=f"{key}4")]  # noqa: E731
    uuid = record(store, SeriesRef(1, title="Harem"), [
        src("mangadex", [r(3.0, raw="3", ext="md3"), r(2.0, raw="2", ext="md2"), r(4.0, raw="4", ext="md4")]),
        src("mangafreak", [r(3.0, "Chapter 3"), *around("mf")]),
        src("weebcentral", [r(3.1, "Chapter 3.1"), r(3.2, "Chapter 3.2"), *around("wc")]),
        src("mangakatana", [r(3.0, "Chapter 3: Chapter 3.1: Roxanne (1)"), *around("mk")]),
        src("clanmanhwa", [r(3.0, "Chapter 3"), r(3.2, "Chapter 3.2"), *around("cm")]),
        src("mangafox", [r(3.0, "Ch.003 - Roxanne Part 1"), r(3.1, "Ch.003.1"), *around("fx")]),
    ])
    return store, uuid


def test_split_chapter_is_one_row_with_parts(tmp_path, auto_split):
    store, uuid = harem(tmp_path)
    matrix = queries.series_matrix(store, uuid)
    rows = cells_by_row(matrix)
    assert list(rows) == ["2", "3", "4"]  # no fake 3.1 / 3.2 rows
    three = rows["3"]
    assert three["weebcentral"] == [("Chapter 3.1", 1), ("Chapter 3.2", 2)]
    assert three["clanmanhwa"] == [("Chapter 3", 1), ("Chapter 3.2", 2)]
    assert three["mangafox"] == [("Ch.003 - Roxanne Part 1", 1), ("Ch.003.1", 2)]
    assert three["mangakatana"] == [("Chapter 3: Chapter 3.1: Roxanne (1)", 1)]
    # one release, no part marker: the whole chapter, or only part 1?
    unresolved = {u["provider_key"]: u["reason"] for u in matrix["unresolved"]}
    assert set(unresolved) == {"mangadex", "mangafreak"}
    assert "whole chapter or only part 1" in unresolved["mangafreak"]


def test_split_parts_never_count_as_the_whole_chapter(tmp_path, auto_split):
    store, uuid = harem(tmp_path)
    with store.read() as conn:
        relations = {row[0] for row in conn.execute(
            "SELECT m.relation FROM catalog_mappings m JOIN catalog_chapters c ON c.uuid=m.chapter_uuid"
            " WHERE c.label='3'")}
    assert relations == {"split_part"}


def test_decimal_extras_are_not_parts(tmp_path):
    store = make_store(tmp_path)
    uuid = record(store, SeriesRef(1, title="A"), [
        src("a", [r(10.0, raw="10", ext="a10"), r(10.5, raw="10.5", ext="a105", title="Side Story")]),
        src("b", [r(10.0, "Chapter 10", ext="b10"), r(10.5, "Chapter 10.5", ext="b105")]),
    ])
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert list(rows) == ["10", "10.5"]


# ------------------------------------------------------------------- offsets

TITLES = ["The Duel", "Aftermath", "A New Blade", "Into the Forest", "The Old Man",
          "Night Raid", "Broken Oath", "The Return"]


def test_consistent_offset_is_proposed_with_evidence(tmp_path):
    store = make_store(tmp_path)
    reference = [r(100.0 + i, raw=str(100 + i), title=t, ext=f"md{i}") for i, t in enumerate(TITLES)]
    shifted = [r(101.0 + i, f"Ep. {101 + i} - {t}", ext=f"s{i}") for i, t in enumerate(TITLES)]
    uuid = record(store, SeriesRef(1, title="A"), [src("mangadex", reference), src("suwa-1", shifted)])
    matrix = queries.series_matrix(store, uuid)
    rows = cells_by_row(matrix)
    assert list(rows) == [str(100 + i) for i in range(len(TITLES))]
    assert rows["100"]["suwa-1"] == [("Ep. 101 - The Duel", None)]
    cell = next(c for row in matrix["rows"] for items in row["cells"].values() for c in items
                if c["raw_name"] == "Ep. 101 - The Duel")
    assert cell["relation"] == "offset"
    assert cell["evidence"]["delta"] == 1 and cell["evidence"]["anchors"] == len(TITLES)


def test_offset_is_not_extrapolated_and_needs_five_anchors(tmp_path):
    store = make_store(tmp_path)
    reference = [r(100.0 + i, raw=str(100 + i), title=t, ext=f"md{i}") for i, t in enumerate(TITLES[:4])]
    shifted = [r(101.0 + i, f"Ep. {101 + i} - {t}", ext=f"s{i}") for i, t in enumerate(TITLES[:4])]
    uuid = record(store, SeriesRef(1, title="A"), [src("mangadex", reference), src("suwa-1", shifted)])
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert "104" in rows and rows["104"] == {"suwa-1": [("Ep. 104 - Into the Forest", None)]}


def test_offset_segment_after_an_inserted_announcement(tmp_path):
    """A source numbers a hiatus notice as a chapter, so everything after it
    is one higher: only that range moves."""
    store = make_store(tmp_path)
    names = TITLES + ["Dawn", "Last Stand"]
    reference = [r(1.0 + i, raw=str(1 + i), title=t, ext=f"md{i}") for i, t in enumerate(names)]
    source = [r(1.0, "Chapter 1 - The Duel", ext="s0"), r(2.0, "Chapter 2 - Hiatus Notice", ext="sx")]
    source += [r(3.0 + i, f"Chapter {3 + i} - {t}", ext=f"s{i + 1}") for i, t in enumerate(names[1:])]
    uuid = record(store, SeriesRef(1, title="A"), [src("mangadex", reference), src("suwa-1", source)])
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert rows["1"]["suwa-1"] == [("Chapter 1 - The Duel", None)]
    assert rows["2"]["suwa-1"] == [("Chapter 3 - Aftermath", None)]
    assert rows["10"]["suwa-1"] == [("Chapter 11 - Last Stand", None)]


def test_title_anchors_inside_one_source(tmp_path):
    store = make_store(tmp_path)
    source = [r(280.0 + i, f"Chapter {280 + i} - {237 + i}", ext=f"s{i}") for i in range(6)]
    uuid = record(store, SeriesRef(1, title="A"), [src("suwa-1", source)])
    rows = cells_by_row(queries.series_matrix(store, uuid))
    assert list(rows) == [str(237 + i) for i in range(6)]


# -------------------------------------------------------------------- ranges

def test_combined_release_covers_each_chapter(tmp_path):
    store = make_store(tmp_path)
    uuid = record(store, SeriesRef(1, title="A"), [
        src("a", [r(10.0, raw=str(n), ext=f"a{n}") for n in (10, 11, 12)]),
        src("b", [r(10.0, "Chapters 10-12", ext="b10")]),
    ])
    matrix = queries.series_matrix(store, uuid)
    rows = cells_by_row(matrix)
    assert all(rows[str(n)]["b"] == [("Chapters 10-12", None)] for n in (10, 11, 12))
    relations = {c["relation"] for row in matrix["rows"] for c in row["cells"].get(
        str(next(col["id"] for col in matrix["columns"] if col["provider"] == "b")), [])}
    assert relations == {"combined"}


# ------------------------------------------------------------------ entries

def test_unlinked_entry_stops_taking_part(tmp_path):
    store = make_store(tmp_path)
    ref = SeriesRef(1, title="A")
    uuid = record(store, ref, [src("a", [r(1.0, raw="1", ext="a1")]), src("b", [r(9.0, raw="9", ext="b9")])],
                  linked=[("a", "x"), ("b", "x")])
    assert "9" in cells_by_row(queries.series_matrix(store, uuid))
    record(store, ref, [src("a", [r(1.0, raw="1", ext="a1")])], linked=[("a", "x")])
    matrix = queries.series_matrix(store, uuid)
    assert "9" not in cells_by_row(matrix)
    assert [c["provider"] for c in matrix["columns"]] == ["a"]
    with store.read() as conn:  # kept as history
        assert conn.execute("SELECT COUNT(*) FROM catalog_releases").fetchone()[0] == 2


def test_add_ons_and_one_sites_wording_do_not_make_an_extra():
    from mangarr.catalog.reconcile import chapter_kind, classify

    assert classify("47", ["Never Give Up (6) + Afterword and Extra Pages"])[0] == "main"
    assert classify("100", ["Miria (3) Uncensored + Extra pages"])[0] == "main"
    assert classify("12.5", ["Side Story: The Beach"])[0] == "extra"
    assert classify("30", ["Side Story + Afterword"])[0] == "extra"
    # one of four sites calls it special: still a story chapter
    assert chapter_kind("47", ["Special Episode", "Chapter 47", "Chapter 47", "Chapter 47"]) == "main"
    assert chapter_kind("12.5", ["Bonus Chapter", "Extra", "Chapter 12.5"]) == "extra"
