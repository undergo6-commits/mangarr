"""Fork: series folders are created when a root folder is set, and a root
folder that series use is only deleted after confirmation."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from mangarr import catalog_bridge
from mangarr.api.series import ensure_series_folder
from mangarr.api.system import delete_root_folder
from mangarr.models import RootFolder, Series
from tests.test_not_source_failures import db_session  # noqa: F401 (fixture)


async def _series(db_session, root_path, folder="Horror RPG Maker Survival Story"):
    root_path.mkdir(exist_ok=True)
    series = Series(title=folder, sort_title=folder.lower(), folder_name=folder,
                    root_folder=RootFolder(path=str(root_path)))
    db_session.add(series)
    await db_session.commit()
    return series


async def test_setting_a_root_creates_the_series_folder(db_session, tmp_path):
    series = await _series(db_session, tmp_path / "smanga")
    folder = await ensure_series_folder(db_session, series.id)
    assert folder == tmp_path / "smanga" / "Horror RPG Maker Survival Story" and folder.is_dir()
    assert await ensure_series_folder(db_session, series.id) == folder  # already there: fine


async def test_an_unreachable_root_creates_nothing(db_session, tmp_path):
    series = await _series(db_session, tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    assert await ensure_series_folder(db_session, series.id) is None
    assert not (tmp_path / "gone").exists()


async def test_deleting_a_used_root_needs_confirmation(db_session, tmp_path):
    series = await _series(db_session, tmp_path / "smanga")
    with pytest.raises(HTTPException) as refused:
        await delete_root_folder(series.root_folder_id, db_session)
    assert refused.value.status_code == 409 and refused.value.detail["series"] == 1
    await delete_root_folder(series.root_folder_id, db_session, force=True)
    await db_session.refresh(series)
    assert series.root_folder_id is None


def test_no_root_folder_is_never_ready():
    r = catalog_bridge.apply_root_check({"state": "ready", "bulk_ok": True, "reasons": []}, has_root=False)
    assert r["state"] == "needs_review" and not r["bulk_ok"] and r["reasons"] == [catalog_bridge.NO_ROOT]
