"""Fork: Suwayomi bridge, per-root-folder naming, and type-based root folders."""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import settings_service
from mangarr.api import system as system_api
from mangarr.library.naming import templates_for
from mangarr.metadata.mangaupdates import series_kind
from mangarr.models import Base, RootFolder
from mangarr.schemas import RootFolderUpdateIn
from mangarr.sources import registry, suwayomi
from mangarr.sources.suwayomi import SourceInfo, SuwayomiClient, SuwayomiSource, chapters_from_nodes


@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'suwa.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def clean_registry():
    yield
    suwayomi.sync(registry.DIRECT_SOURCES, {"suwayomi_enabled": "false"})


def test_chapter_nodes_become_source_chapters():
    nodes = [
        {"id": 11, "name": "Chapter 2: The Return", "chapterNumber": 2.0, "scanlator": "Flame", "sourceOrder": 0},
        {"id": 10, "name": "Vol.1 Ch.1", "chapterNumber": 1.0, "scanlator": None, "sourceOrder": 1},
        {"id": 9, "name": "Notice", "chapterNumber": -1.0, "sourceOrder": 2},
    ]
    chapters = chapters_from_nodes("suwa-5", nodes)
    assert [(c.external_id, c.number, c.volume, c.title, c.group) for c in chapters] == [
        ("10", 1.0, 1, "", ""),
        ("11", 2.0, None, "The Return", "Flame"),
    ]


async def test_source_calls_suwayomi_and_makes_page_urls_absolute(monkeypatch):
    calls = []

    async def fake_gql(self, query, client=None):
        calls.append(query)
        if "fetchSourceManga" in query:
            return {"fetchSourceManga": {"mangas": [
                {"id": 7, "title": "Solo Leveling", "realUrl": "https://site/x", "thumbnailUrl": "/api/v1/manga/7/thumbnail"},
            ]}}
        if "fetchChapterPages" in query:
            return {"fetchChapterPages": {"pages": ["/api/v1/manga/7/chapter/1/page/0"]}}
        raise AssertionError(query)

    monkeypatch.setattr(SuwayomiClient, "gql", fake_gql)
    src = SuwayomiSource(SourceInfo("123", "Asura Scans", "en"), SuwayomiClient("http://suwa:4567/"))
    results = await src.search_series('Solo "Leveling"')
    assert (results[0].external_id, results[0].cover_url) == ("7", "http://suwa:4567/api/v1/manga/7/thumbnail")
    assert 'source: "123"' in calls[0] and 'query: "Solo \\"Leveling\\""' in calls[0]
    assert await src.get_pages("55") == ["http://suwa:4567/api/v1/manga/7/chapter/1/page/0"]


def test_sync_registers_selected_sources_and_removes_others():
    values = {
        "suwayomi_enabled": "true", "suwayomi_url": "http://suwa:4567",
        "suwayomi_sources": json.dumps([{"id": "1", "name": "A", "lang": "en"}, {"id": "2", "name": "B"}]),
    }
    suwayomi.sync(registry.DIRECT_SOURCES, values)
    assert {"suwa-1", "suwa-2"} <= set(registry.DIRECT_SOURCES)
    values["suwayomi_sources"] = json.dumps([{"id": "2", "name": "B"}])
    suwayomi.sync(registry.DIRECT_SOURCES, values)
    assert "suwa-1" not in registry.DIRECT_SOURCES and "suwa-2" in registry.DIRECT_SOURCES
    assert "asura" in registry.DIRECT_SOURCES  # built-ins untouched


async def test_selected_sources_get_enable_flags_and_can_be_disabled(session):
    await settings_service.set_many(session, {
        "suwayomi_enabled": "true", "suwayomi_url": "http://suwa:4567",
        "suwayomi_sources": json.dumps([{"id": "9", "name": "X"}]),
    })
    values = await settings_service.get_all(session)
    assert values["source_suwa-9_enabled"] == "true"
    await registry.apply_settings(session)
    assert "suwa-9" in [s.name for s in registry.enabled_direct_sources(await settings_service.get_all(session))]

    await settings_service.set_many(session, {"source_suwa-9_enabled": "false"})
    assert (await settings_service.get_all(session))["source_suwa-9_enabled"] == "false"
    assert await settings_service.get(session, "source_suwa-9_enabled") == "false"
    with pytest.raises(ValueError):
        settings_service.validate({"suwayomi_sources": "not json"})


def test_templates_follow_the_root_folder():
    values = {"naming_template": "G {chapter}", "naming_template_no_volume": "GN {chapter}"}
    plain = SimpleNamespace(root_folder=SimpleNamespace(naming_template="", naming_template_no_volume=""))
    own = SimpleNamespace(root_folder=SimpleNamespace(naming_template="R {chapter}", naming_template_no_volume=""))
    assert templates_for(plain, values) == ("G {chapter}", "GN {chapter}")
    assert templates_for(own, values) == ("R {chapter}", "GN {chapter}")
    assert templates_for(SimpleNamespace(root_folder=None), values) == ("G {chapter}", "GN {chapter}")


async def test_root_folder_update_validates(session, tmp_path):
    folder = RootFolder(path=str(tmp_path))
    session.add(folder)
    await session.commit()

    out = await system_api.update_root_folder(folder.id, RootFolderUpdateIn(
        naming_template="{series} - Ch. {chapter:04.1f}", content_types=["Manhwa", "manhua"],
    ), session)
    assert (out.naming_template, out.content_types) == ("{series} - Ch. {chapter:04.1f}", "manhwa,manhua")

    with pytest.raises(HTTPException) as bad_type:
        await system_api.update_root_folder(folder.id, RootFolderUpdateIn(content_types=["comics"]), session)
    assert bad_type.value.status_code == 422
    with pytest.raises(HTTPException) as bad_template:
        await system_api.update_root_folder(folder.id, RootFolderUpdateIn(naming_template="{nope}"), session)
    assert bad_template.value.status_code == 422


def test_mangaupdates_type_maps_to_kind():
    assert [series_kind(t) for t in ("Manga", "Manhwa", "Manhua", "Novel", None)] == [
        "manga", "manhwa", "manhua", "other", "",
    ]


def test_suwayomi_sources_have_readable_names():
    assert SourceInfo("1", "Asura Scans (EN)", "en").label == "Asura Scans (EN) · Suwayomi"
    assert SourceInfo("2", "Flame Comics", "en").label == "Flame Comics (EN) · Suwayomi"
    suwayomi.sync(registry.DIRECT_SOURCES, {
        "suwayomi_enabled": "true", "suwayomi_url": "http://suwa:4567",
        "suwayomi_sources": json.dumps([{"id": "7", "name": "Flame Comics", "lang": "en"}]),
    })
    assert registry.display_name("suwa-7") == "Flame Comics (EN) · Suwayomi"
    assert registry.display_name("asura") == "asura"


async def test_suwayomi_errors_are_classified(monkeypatch):
    import httpx

    from mangarr.sources.suwayomi import SuwayomiServerError, SuwayomiSourceError, is_server_failure
    from mangarr.util import is_transient_error

    def respond(payload, status=200):
        async def fake_request(client, method, url, **kwargs):
            return httpx.Response(status, json=payload, request=httpx.Request(method, url))
        monkeypatch.setattr(suwayomi, "rl_request", fake_request)

    client = SuwayomiClient("http://suwa:4567")
    respond({"errors": [{"message": "Exception while fetching data (/fetchChapterPages) : "
                                    "org.h2.jdbc.JdbcSQLNonTransientConnectionException: "
                                    "The database has been closed [90098-240]"}]})
    with pytest.raises(SuwayomiServerError) as server:
        await client.gql("{ x }")
    assert is_transient_error(server.value) and is_server_failure(server.value)

    respond({"errors": [{"message": "Exception while fetching data: java.net.SocketTimeoutException: timeout"}]})
    with pytest.raises(SuwayomiSourceError) as site:
        await client.gql("{ x }")
    assert is_transient_error(site.value) and not is_server_failure(site.value)

    respond({"errors": [{"message": "Exception while fetching data: chapter not found"}]})
    with pytest.raises(suwayomi.SuwayomiError) as permanent:
        await client.gql("{ x }")
    assert not is_transient_error(permanent.value)

    respond({}, status=503)
    with pytest.raises(SuwayomiServerError):
        await client.gql("{ x }")


def test_a_burst_of_suwayomi_server_failures_pauses_every_suwayomi_source():
    from mangarr.jobs import tasks
    from mangarr.sources.suwayomi import SuwayomiServerError

    suwayomi.sync(registry.DIRECT_SOURCES, {
        "suwayomi_enabled": "true", "suwayomi_url": "http://suwa:4567",
        "suwayomi_sources": json.dumps([{"id": "1", "name": "A"}, {"id": "2", "name": "B"}]),
    })
    error = SuwayomiServerError("database has been closed")
    tasks._note_download_failure("suwa-1", error)
    tasks._note_download_failure("suwa-2", error)
    assert not tasks._source_cooling_down("suwa-1")      # two failures: not yet
    tasks._note_download_failure("suwa-1", error)
    assert tasks._source_cooling_down("suwa-1") and tasks._source_cooling_down("suwa-2")
    assert not tasks._source_cooling_down("mangadex")


def test_suwayomi_web_url_must_be_http():
    import pytest as _pytest

    from mangarr import settings_service

    values = {**settings_service.DEFAULTS, "suwayomi_web_url": "192.168.1.250:4567"}
    with _pytest.raises(ValueError, match="suwayomi_web_url"):
        settings_service.validate(values)
    settings_service.validate({**values, "suwayomi_web_url": "http://192.168.1.250:4567"})
