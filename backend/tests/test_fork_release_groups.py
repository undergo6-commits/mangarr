"""Fork: release (group) labels per chapter — display only."""

from types import SimpleNamespace

from sqlalchemy.ext.asyncio import create_async_engine

from mangarr import db
from mangarr.models import Base
from mangarr.release_groups import apply_listed_groups, is_official, split_groups


def ch(number, listed="", excluded=False):
    return SimpleNamespace(number=number, listed_groups=listed, excluded=excluded)


def sc(number, group):
    return SimpleNamespace(number=number, group=group)


def test_complete_pass_replaces_and_partial_pass_only_adds():
    existing = {3.0: ch(3.0, "Old Team"), 3.1: ch(3.1), 4.0: ch(4.0, "Kept")}
    fetched = {
        "weebcentral": [sc(3.0, ""), sc(3.1, "")],          # no group data: adds nothing
        "suwa-1": [sc(3.0, "Project Time"), sc(3.1, "Articuno")],
        "mangadex": [sc(3.0, "Project  Time ")],           # whitespace collapsed
    }

    apply_listed_groups(existing, fetched, complete=True)
    assert split_groups(existing[3.0].listed_groups) == ["Project Time"]
    assert split_groups(existing[3.1].listed_groups) == ["Articuno"]
    assert existing[4.0].listed_groups == ""   # nobody lists 4 any more

    existing[4.0].listed_groups = "Kept"
    apply_listed_groups(existing, {"suwa-1": [sc(4.0, "New")]}, complete=False)
    assert split_groups(existing[4.0].listed_groups) == ["Kept", "New"]


def test_excluded_chapters_are_left_alone():
    existing = {5.0: ch(5.0, "", excluded=True)}
    apply_listed_groups(existing, {"suwa-1": [sc(5.0, "Group")]}, complete=True)
    assert existing[5.0].listed_groups == ""


def test_official_matching():
    names = ["MANGA UP!", "Seven Seas"]
    assert is_official("Manga Up", names)
    assert is_official("seven seas", names)
    assert is_official("Kodansha (Official)", names)
    assert not is_official("Project Time", names)
    assert not is_official("", names)


async def test_existing_database_gains_the_column_and_keeps_its_chapters(tmp_path, monkeypatch):
    """The new column is added in place; existing rows keep every value."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.exec_driver_sql("ALTER TABLE chapters DROP COLUMN listed_groups")
        await conn.exec_driver_sql(
            "INSERT INTO series (id, title, sort_title, folder_name, alt_titles, description, status, monitored, folder_pinned, added_at, search_title, search_templates, monitor_mode, source_priority, blocked_sources, preferred_groups, blocked_groups, upgrades_enabled, upgrade_cutoff, merge_volumes, genres, cover_url, banner_url) "
            "VALUES (1, 'Harem', 'harem', 'Harem', '', '', 'unknown', 1, 0, '2026-01-01', '', '', 'all', '', '', '', '', 0, '', 0, '', '', '')"
        )
        await conn.exec_driver_sql(
            "INSERT INTO chapters (id, series_id, number, title, title_source, volume_source, title_locked, volume_locked, excluded, monitored, downloaded, file_path, file_source, file_group, pdf_mapping) "
            "VALUES (7, 1, 3.1, 'Part', '', '', 0, 0, 0, 1, 1, '/lib/Harem/Ch. 0003.1.cbz', 'weebcentral', 'Articuno', '')"
        )

    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db.config, "data_dir", tmp_path)
    await db.init_db()

    async with engine.connect() as conn:
        columns = {row[1] for row in (await conn.exec_driver_sql("PRAGMA table_info(chapters)")).fetchall()}
        row = (await conn.exec_driver_sql(
            "SELECT number, file_path, file_group, downloaded, listed_groups FROM chapters WHERE id = 7"
        )).fetchone()
    await engine.dispose()

    assert "listed_groups" in columns
    assert tuple(row) == (3.1, "/lib/Harem/Ch. 0003.1.cbz", "Articuno", 1, "")
