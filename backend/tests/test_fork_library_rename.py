"""Fork: System → Cleanup → Rename library (preview state and apply guard)."""

from mangarr.jobs import library_rename
from mangarr.library.rename import RenameItem


def _reset():
    library_rename.state.update(running=False, applying=False, findings=[], skipped=[])
    library_rename._items.clear()


def test_apply_is_refused_while_a_preview_or_rename_runs():
    _reset()
    library_rename.state["running"] = True
    assert not library_rename.start_apply(None)
    library_rename.state.update(running=False, applying=True)
    assert not library_rename.start_apply(None)
    _reset()


def test_apply_with_nothing_listed_starts_nothing():
    _reset()
    assert library_rename.start_apply([1, 2])
    assert not library_rename.state["applying"]


def test_series_items_lists_the_full_preview():
    _reset()
    library_rename._items[7] = [RenameItem(
        chapter_ids=[1], current_path="/lib/S/S Vol. 01 Ch. 0001.cbz",
        new_path="/lib/S/S - Ch. 0001.cbz", conflict=False,
    )]
    items = library_rename.series_items(7)
    assert items == [{"current": "S Vol. 01 Ch. 0001.cbz", "new": "S - Ch. 0001.cbz",
                      "conflict": False, "folder": "/lib/S"}]
    assert library_rename.series_items(8) is None
    snap = library_rename.snapshot()
    assert snap["files"] == 0
    _reset()
