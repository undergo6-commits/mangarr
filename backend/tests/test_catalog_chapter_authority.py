from types import SimpleNamespace

from mangarr.chapter_authority import creation_filter, effective_mode


def test_catalog_accepts_only_expected_numbers():
    allowed = creation_filter("catalog", {}, [], {0, 1, 2.5})
    assert allowed("any", 0)
    assert allowed("any", 2.5)
    assert not allowed("any", 3)
    assert not allowed("any", 1.1)


def test_catalog_missing_evidence_fails_closed():
    for evidence in (None, set()):
        allowed = creation_filter("catalog", {}, [], evidence)
        assert not allowed("source", 1)


def test_catalog_is_opt_in():
    series = SimpleNamespace(chapter_list_mode="")
    assert effective_mode(series, {}) == "all"
    assert effective_mode(series, {"chapter_list_mode": "catalog"}) == "catalog"
    series.chapter_list_mode = "main"
    assert effective_mode(series, {"chapter_list_mode": "catalog"}) == "main"
