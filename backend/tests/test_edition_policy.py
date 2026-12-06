from types import SimpleNamespace
import pytest
from mangarr.edition_policy import assess_volume, chapter_key


def manifest(numbers):
    return SimpleNamespace(state="verified", language="en", catalog_id=42,
                           publisher="Publisher", evidence_url="https://example.org",
                           reviewed_at=True, expected_chapters=numbers)


def chapter(number, path):
    return SimpleNamespace(number=number, file_path=path, excluded=False, downloaded=True)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "1e999", "0.000000001", True])
def test_invalid_chapter_number(value):
    with pytest.raises(ValueError):
        chapter_key(value)


def test_decimal_identity():
    assert chapter_key("1.50") == chapter_key(1.5)


def test_complete_inventory():
    assert assess_volume(manifest(["1", "1.5"]), 42,
                         [chapter(1, "a.cbz"), chapter(1.5, "b.cbz")])["ready"]


def test_archive_shared_outside_volume():
    assert not assess_volume(manifest(["1"]), 42,
                              [chapter(1, "a.cbz"), chapter(2, "a.cbz")])["ready"]


@pytest.mark.parametrize("numbers", [["1", "1.0"], ["NaN"], [], None])
def test_invalid_manifest(numbers):
    assert not assess_volume(manifest(numbers), 42, [])["ready"]


def test_wrong_catalog():
    assert not assess_volume(manifest(["1"]), 43, [chapter(1, "a.cbz")])["ready"]
