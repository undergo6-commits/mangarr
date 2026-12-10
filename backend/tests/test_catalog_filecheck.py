"""Fork: catalog file check — checking chapter files against the catalog."""

from __future__ import annotations

from mangarr.catalog import filecheck
from mangarr.catalog.filecheck import (
    FileFacts,
    build_index,
    check,
    distinctive,
    name_keys,
    norm,
)
from tests.test_catalog_reconcile import TITLES
from tests.test_catalog_review import _shifted_series
from tests.test_catalog_verify import _accept_all


def _index(tmp_path):
    store, uuid = _shifted_series(tmp_path)   # site b numbers one higher than site a
    _accept_all(store, uuid)
    return build_index(store, uuid)


def test_names_compare_without_case_punctuation_or_padding():
    assert norm("Chapter 001") == norm("chapter 1") == "chapter 1"
    assert norm("Ep. 0101 - The Duel") == "ep 101 the duel"
    assert name_keys("Asura_Chapter 005") == ["asura chapter 5", "chapter 5"]
    assert not distinctive(norm("Chapter 12.5"))
    assert not distinctive(norm("Vol. 3 Ch. 25"))
    assert distinctive(norm("The Duel"))


def test_download_from_a_confirmed_release_verifies(tmp_path):
    idx = _index(tmp_path)
    v = check(idx, FileFacts(label="100", stem="S - Ch. 0100", number=100, download=("a", "a0")))
    assert (v.v, v.how) == ("verified", "download")


def test_offset_site_file_name_shows_the_real_chapter(tmp_path):
    idx = _index(tmp_path)
    # linked by number to 101, but site b's "Ep. 101" is chapter 100
    v = check(idx, FileFacts(label="101", stem=f"Ep. 101 - {TITLES[0]}", number=101, origin="b"))
    assert (v.v, v.labels, v.how) == ("disagree", ["100"], "file name")


def test_site_numbering_when_the_name_differs(tmp_path):
    idx = _index(tmp_path)
    v = check(idx, FileFacts(label="101", stem="Chapter 101", number=101, origin="b"))
    assert (v.v, v.labels, v.how) == ("disagree", ["100"], "site numbering")
    v = check(idx, FileFacts(label="101", stem="Chapter 101", number=101, origin="a"))
    assert (v.v, v.how) == ("verified", "site numbering")


def test_a_bare_number_is_no_evidence(tmp_path):
    idx = _index(tmp_path)
    assert check(idx, FileFacts(label="101", stem="Chapter 101", number=101)).v == "none"
    assert check(idx, FileFacts(label="101", stem="x", title="Chapter 101")).v == "none"


def test_unconfirmed_mappings_are_no_evidence(tmp_path):
    store, uuid = _shifted_series(tmp_path)   # nothing confirmed
    idx = build_index(store, uuid)
    assert check(idx, FileFacts(label="100", stem="x", download=("a", "a0"))).v == "none"


def test_releases_that_disagree_with_each_other_are_ambiguous(tmp_path):
    idx = _index(tmp_path)
    idx.numbers["b"][101.0].add(("a", "a1"))   # two releases numbered 101: chapters 100 and 101
    v = check(idx, FileFacts(label="101", stem="nothing", number=101, origin="b"))
    assert v.v == "none"


def test_a_real_title_is_evidence(tmp_path):
    from mangarr.catalog.observations import SeriesRef, record
    from mangarr.catalog.store import CatalogStore
    from tests.test_catalog_reconcile import r, src

    store = CatalogStore(tmp_path / "catalog.db")
    store.ensure_schema()
    uuid = record(store, SeriesRef(1, title="T"), [
        src("a", [r(float(n), raw=str(n), title=TITLES[n], ext=f"a{n}") for n in range(1, len(TITLES))]),
        src("b", [r(float(n), raw=str(n), title=TITLES[n], ext=f"b{n}") for n in range(1, len(TITLES))]),
    ])
    _accept_all(store, uuid)
    idx = build_index(store, uuid)
    assert check(idx, FileFacts(label="3", stem="x", title=TITLES[3])).v == "verified"
    v = check(idx, FileFacts(label="4", stem="x", title=TITLES[3]))
    assert (v.v, v.labels, v.how) == ("disagree", ["3"], "title")


def test_the_module_stays_independent():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(filecheck.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 2:
            raise AssertionError(f"filecheck imports operational code: {node.module}")
