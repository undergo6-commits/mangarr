import asyncio
import json

import pytest
import respx
from httpx import Response

from mangarr import kavita
from mangarr.kavita import KavitaError, KavitaLibrary

BASE = "http://kavita.test"

AUTH_BODY = {"token": "jwt-token", "kavitaVersion": "0.9.0.2", "username": "u"}

LIBRARIES_BODY = [
    {"id": 3, "name": "Manga", "folders": ["/data/manga"]},
    {"id": 5, "name": "DC Comics", "folders": ["/data/comics/DC"]},
]

ENABLED = {
    "kavita_enabled": "true",
    "kavita_url": BASE,
    "kavita_api_key": "key",
    "kavita_scan_mode": "series",
    "kavita_library_map": "",
}


def mock_auth():
    return respx.post(f"{BASE}/api/Plugin/authenticate").mock(
        return_value=Response(200, json=AUTH_BODY)
    )


def mock_libraries():
    return respx.get(f"{BASE}/api/Library/libraries").mock(
        return_value=Response(200, json=LIBRARIES_BODY)
    )


# ------------------------------------------------------------------- client

@respx.mock
async def test_authenticate_exchanges_api_key_for_bearer_token():
    auth = mock_auth()
    libs = mock_libraries()
    version, libraries = await kavita.test_connection(BASE, "sekrit")
    assert version == "0.9.0.2"
    assert [lib.name for lib in libraries] == ["Manga", "DC Comics"]
    assert auth.calls[0].request.url.params["apiKey"] == "sekrit"
    assert auth.calls[0].request.url.params["pluginName"] == "mangarr"
    assert libs.calls[0].request.headers["authorization"] == "Bearer jwt-token"


@respx.mock
async def test_bad_api_key_raises():
    respx.post(f"{BASE}/api/Plugin/authenticate").mock(return_value=Response(401))
    with pytest.raises(KavitaError, match="rejected the API key"):
        await kavita.test_connection(BASE, "nope")


@respx.mock
async def test_non_kavita_host_raises_readable_error():
    respx.post(f"{BASE}/api/Plugin/authenticate").mock(
        return_value=Response(200, text="<html>hello</html>")
    )
    with pytest.raises(KavitaError, match="did not return a Kavita API response"):
        await kavita.test_connection(BASE, "key")


@respx.mock
async def test_scan_endpoints_send_kavita_payloads():
    mock_auth()
    lib_scan = respx.post(f"{BASE}/api/Library/scan").mock(return_value=Response(200))
    series_scan = respx.post(f"{BASE}/api/Series/scan").mock(return_value=Response(200))
    client = kavita.KavitaClient(BASE, "key")
    try:
        await client.scan_library(3)
        await client.scan_series(3, 105)
    finally:
        await client.close()
    assert lib_scan.calls[0].request.url.params["libraryId"] == "3"
    assert json.loads(series_scan.calls[0].request.content) == {
        "libraryId": 3, "seriesId": 105, "forceUpdate": False,
    }


@respx.mock
async def test_find_series_id_matches_loosely_but_rejects_other_titles():
    mock_auth()
    respx.get(f"{BASE}/api/Search/search").mock(return_value=Response(200, json={
        "series": [
            {"seriesId": 9, "name": "Spy x Family Bonus", "libraryId": 3},
            {"seriesId": 7, "name": "Spy × Family", "libraryId": 3},
        ]
    }))
    client = kavita.KavitaClient(BASE, "key")
    try:
        assert await client.find_series_id(3, ["Spy x Family"]) == 7
        assert await client.find_series_id(3, ["Chainsaw Man"]) is None
    finally:
        await client.close()


@respx.mock
async def test_find_series_id_ignores_other_libraries():
    mock_auth()
    respx.get(f"{BASE}/api/Search/search").mock(return_value=Response(200, json={
        "series": [{"seriesId": 9, "name": "Berserk", "libraryId": 5}]
    }))
    client = kavita.KavitaClient(BASE, "key")
    try:
        assert await client.find_series_id(3, ["Berserk"]) is None
    finally:
        await client.close()


@respx.mock
async def test_expired_token_is_refreshed_once():
    auth = mock_auth()
    route = respx.get(f"{BASE}/api/Library/libraries").mock(
        side_effect=[Response(401), Response(200, json=LIBRARIES_BODY)]
    )
    client = kavita.KavitaClient(BASE, "key")
    try:
        assert len(await client.libraries()) == 2
    finally:
        await client.close()
    assert len(auth.calls) == 2
    assert route.call_count == 2


# ----------------------------------------------------------- library mapping

def test_match_library_matches_on_shared_path_tail():
    libs = [
        KavitaLibrary(3, "Manga", ["/data/manga"]),
        KavitaLibrary(5, "Comics", ["/data/comics/DC"]),
    ]
    # identical mount
    assert kavita.match_library(libs, "/data/manga").id == 3
    # same share, different mount point in each container
    assert kavita.match_library(libs, "/mnt/media/manga").id == 3
    assert kavita.match_library(libs, "/srv/comics/DC").id == 5


def test_match_library_rejects_a_differently_named_folder():
    libs = [KavitaLibrary(3, "Manga", ["/data/manga"])]
    # "data" is shared, but the library folders themselves are unrelated
    assert kavita.match_library(libs, "/data/books") is None
    assert kavita.match_library(libs, "") is None


def test_match_library_prefers_the_longest_tail():
    libs = [
        KavitaLibrary(1, "Broad", ["/media/manga"]),
        KavitaLibrary(2, "Exact", ["/tank/library/manga"]),
    ]
    assert kavita.match_library(libs, "/tank/library/manga").id == 2


def test_parse_library_map_survives_garbage():
    assert kavita.parse_library_map('{"1": 3, "2": 5}') == {1: 3, 2: 5}
    assert kavita.parse_library_map("") == {}
    assert kavita.parse_library_map("not json") == {}
    assert kavita.parse_library_map("[1,2]") == {}
    assert kavita.parse_library_map('{"1": "x", "y": 2, "3": 4}') == {3: 4}


@respx.mock
async def test_explicit_mapping_wins_over_path_match():
    mock_auth()
    mock_libraries()
    client = kavita.KavitaClient(BASE, "key")
    values = {**ENABLED, "kavita_library_map": '{"1": 5}'}
    try:
        # path says Manga (3), the explicit map says DC Comics (5)
        assert await kavita.resolve_library_id(client, values, 1, "/data/manga") == 5
        # a root folder with no override still falls back to the path match
        assert await kavita.resolve_library_id(client, values, 2, "/data/manga") == 3
        # nothing matches: refuse rather than scan an unrelated library
        assert await kavita.resolve_library_id(client, values, 2, "/elsewhere") is None
    finally:
        await client.close()



# ---------------------------------------------------------------- validation

def test_validate_settings_requires_a_usable_connection_when_enabled():
    kavita.validate_settings({"kavita_enabled": "false", "kavita_url": ""})
    kavita.validate_settings(ENABLED)
    with pytest.raises(ValueError, match="kavita_url is required"):
        kavita.validate_settings({**ENABLED, "kavita_url": ""})
    with pytest.raises(ValueError, match="kavita_api_key is required"):
        kavita.validate_settings({**ENABLED, "kavita_api_key": ""})
    with pytest.raises(ValueError, match="valid http"):
        kavita.validate_settings({**ENABLED, "kavita_url": "kavita:5000"})
    with pytest.raises(ValueError, match="kavita_scan_mode"):
        kavita.validate_settings({**ENABLED, "kavita_scan_mode": "everything"})
    with pytest.raises(ValueError, match="valid JSON"):
        kavita.validate_settings({**ENABLED, "kavita_library_map": "{oops"})
    with pytest.raises(ValueError, match="JSON object"):
        kavita.validate_settings({**ENABLED, "kavita_library_map": "[1]"})



@respx.mock
async def test_a_title_held_twice_by_kavita_is_treated_as_no_match():
    """Scanning the wrong duplicate would leave the new chapters undiscovered;
    giving up here means a library scan, which always finds them."""
    mock_auth()
    respx.get(f"{BASE}/api/Search/search").mock(return_value=Response(200, json={
        "series": [
            {"seriesId": 11, "name": "Berserk", "libraryId": 3},
            {"seriesId": 12, "name": "Berserk", "libraryId": 3},
        ]
    }))
    client = kavita.KavitaClient(BASE, "key")
    try:
        assert await client.find_series_id(3, ["Berserk"]) is None
    finally:
        await client.close()


# --------------------------------------------------- scan targeting and pacing

def _berserk_kavita(scans: list):
    """Kavita library 3 already holds an unrelated "Berserk" (id 7); search is
    a substring match, like Kavita's own."""
    known = [
        {"seriesId": 7, "name": "Berserk", "libraryId": 3},
        {"seriesId": 9, "name": "Kagurabachi", "libraryId": 3},
        {"seriesId": 10, "name": "Dandadan", "libraryId": 3},
    ]

    def search(request):
        query = request.url.params["queryString"].lower()
        return Response(200, json={
            "series": [s for s in known if query in s["name"].lower()]
        })

    def scan(request):
        scans.append(json.loads(request.content)["seriesId"])
        return Response(200)

    mock_auth()
    mock_libraries()
    respx.get(f"{BASE}/api/Search/search").mock(side_effect=search)
    respx.post(f"{BASE}/api/Series/scan").mock(side_effect=scan)
    return respx.post(f"{BASE}/api/Library/scan").mock(return_value=Response(200))



def test_validate_settings_checks_the_path_map():
    kavita.validate_settings({**ENABLED, "kavita_path_map": '{"1": "Z:\\\\Manga"}'})
    with pytest.raises(ValueError, match="kavita_path_map must be valid JSON"):
        kavita.validate_settings({**ENABLED, "kavita_path_map": "{oops"})


# ------------------------------------------- library ties and Kavita paths

def test_two_equally_good_library_matches_are_refused():
    # review KAV-07: guessing between them could scan the wrong library
    libs = [KavitaLibrary(1, "A", ["/a/manga"]), KavitaLibrary(2, "B", ["/b/manga"])]
    assert kavita.match_library(libs, "/data/manga") is None
    # a longer shared tail still decides
    libs.append(KavitaLibrary(3, "C", ["/x/data/manga"]))
    assert kavita.match_library(libs, "/data/manga").id == 3


def test_kavita_series_folder_uses_map_then_library_folder():
    lib = KavitaLibrary(3, "Manga", ["/data/manga"])
    assert kavita.kavita_series_folder(ENABLED, 1, "/mnt/smb/manga", "One Piece", lib) == "/data/manga/One Piece"
    mapped = {**ENABLED, "kavita_path_map": '{"1": "Z:\\\\ArrTest\\\\Manga"}'}
    assert kavita.kavita_series_folder(mapped, 1, "/mnt/smb/manga", "One Piece", lib) == "Z:/ArrTest/Manga/One Piece"
    # an explicitly mapped library with one unrelated folder still works
    other = KavitaLibrary(4, "Other", ["/srv/stuff"])
    assert kavita.kavita_series_folder(ENABLED, 1, "/mnt/smb/manga", "X", other) == "/srv/stuff/X"
    assert kavita.kavita_series_folder(ENABLED, 1, "/mnt/smb/manga", "X", None) is None


@respx.mock
async def test_find_series_by_folder_sends_the_folder_filter_and_falls_back_on_errors():
    mock_auth()
    route = respx.post(f"{BASE}/api/Series/v2").mock(side_effect=[
        Response(200, json=[{"id": 42, "libraryId": 3, "name": "X"}]),
        Response(400),
    ])
    client = kavita.KavitaClient(BASE, "key")
    try:
        assert await client.find_series_by_folder(3, "/data/manga/X") == 42
        assert await client.find_series_by_folder(3, "/data/manga/Y") is None
    finally:
        await client.close()
    body = json.loads(route.calls[0].request.content)
    assert body["statements"] == [{"field": 24, "comparison": 0, "value": "/data/manga/X"}]


# ------------------------------------------------ persistent scan queue

from datetime import timedelta  # noqa: E402

from sqlalchemy import select, update  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from mangarr import kavita_sync  # noqa: E402
from mangarr.models import Base, KavitaSync, RootFolder, Series  # noqa: E402


@pytest.fixture
async def maker(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kavita.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(kavita_sync, "session_scope", made)
    settings = dict(ENABLED)

    async def get_all(session):
        return dict(settings)

    monkeypatch.setattr(kavita_sync.settings_service, "get_all", get_all)
    kavita_sync._library_scanned_at.clear()
    async with made() as session:
        session.add(RootFolder(id=1, path="/data/manga"))
        await session.commit()
    yield made
    kavita_sync._library_scanned_at.clear()
    await engine.dispose()


async def add_series(maker, title: str, **extra) -> int:
    async with maker() as session:
        series = Series(title=title, sort_title=title.lower(), folder_name=title, root_folder_id=1, **extra)
        session.add(series)
        await session.commit()
        return series.id


async def make_due(maker):
    async with maker() as session:
        await session.execute(update(KavitaSync).values(due_at=kavita_sync.utcnow() - timedelta(minutes=1)))
        await session.commit()


async def row(maker, series_id: int) -> KavitaSync:
    async with maker() as session:
        return await session.get(KavitaSync, series_id)


def kavita_with(series_by_folder: dict[str, int], search: list[dict] | None = None):
    """Kavita library 3 at /data/manga; the folder lookup answers from
    `series_by_folder`, title search from `search`."""
    mock_auth()
    mock_libraries()
    scans: list[int] = []

    def by_folder(request):
        value = json.loads(request.content)["statements"][0]["value"]
        found = series_by_folder.get(value)
        return Response(200, json=[{"id": found, "libraryId": 3}] if found else [])

    def series_scan(request):
        scans.append(json.loads(request.content)["seriesId"])
        return Response(200)

    respx.post(f"{BASE}/api/Series/v2").mock(side_effect=by_folder)
    respx.get(f"{BASE}/api/Search/search").mock(return_value=Response(200, json={"series": search or []}))
    respx.post(f"{BASE}/api/Series/scan").mock(side_effect=series_scan)
    library = respx.post(f"{BASE}/api/Library/scan").mock(return_value=Response(200))
    return scans, library


@respx.mock
async def test_one_import_scans_only_its_series(maker):
    sid = await add_series(maker, "One-Punch Man")
    scans, library = kavita_with({"/data/manga/One-Punch Man": 42})
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    assert scans == [42] and library.call_count == 0
    state = await row(maker, sid)
    assert not state.pending and state.kavita_series_id == 42 and state.last_scan_kind == "series"


@respx.mock
async def test_a_hundred_imports_make_one_scan(maker):
    sid = await add_series(maker, "Dandadan")
    scans, _ = kavita_with({"/data/manga/Dandadan": 7})
    for _ in range(100):
        await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    await kavita_sync.process_queue()
    assert scans == [7]


@respx.mock
async def test_remembered_id_skips_the_lookup(maker):
    sid = await add_series(maker, "Kagurabachi")
    scans, _ = kavita_with({"/data/manga/Kagurabachi": 9})
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    await kavita_sync.request_scan(sid, immediate=True)
    await kavita_sync.process_queue()
    assert scans == [9, 9]
    folder_calls = [c for c in respx.calls if c.request.url.path == "/api/Series/v2"]
    assert len(folder_calls) == 1


@respx.mock
async def test_failed_scan_survives_a_restart_and_resumes(maker):
    sid = await add_series(maker, "Chainsaw Man")
    mock_auth()
    respx.get(f"{BASE}/api/Library/libraries").mock(side_effect=[Response(503), Response(200, json=LIBRARIES_BODY)])
    respx.post(f"{BASE}/api/Series/v2").mock(return_value=Response(200, json=[{"id": 5, "libraryId": 3}]))
    series_scan = respx.post(f"{BASE}/api/Series/scan").mock(return_value=Response(200))
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    state = await row(maker, sid)
    assert state.pending and state.attempts == 1 and "503" in state.last_error
    # "restart": nothing in memory, the row is all there is
    kavita_sync._library_scanned_at.clear()
    await make_due(maker)
    await kavita_sync.process_queue()
    state = await row(maker, sid)
    assert not state.pending and state.attempts == 0 and state.last_error == ""
    assert series_scan.call_count == 1


def test_backoff_grows_and_is_capped():
    assert kavita_sync.backoff(1) == timedelta(minutes=1)
    assert kavita_sync.backoff(2) == timedelta(minutes=2)
    assert kavita_sync.backoff(50) == timedelta(hours=1)


@respx.mock
async def test_new_series_library_scans_are_rate_limited(maker):
    first = await add_series(maker, "New One")
    second = await add_series(maker, "New Two")
    third = await add_series(maker, "New Three")
    _, library = kavita_with({})
    # two new series in one pass: one library scan covers both
    await kavita_sync.request_scan(first)
    await kavita_sync.request_scan(second)
    await make_due(maker)
    await kavita_sync.process_queue()
    assert library.call_count == 1
    assert not (await row(maker, first)).pending and not (await row(maker, second)).pending
    # another new series minutes later waits for the 10-minute window
    await kavita_sync.request_scan(third)
    await make_due(maker)
    await kavita_sync.process_queue()
    assert library.call_count == 1
    waiting = await row(maker, third)
    assert waiting.pending and not waiting.last_error
    assert kavita_sync._aware(waiting.due_at) > kavita_sync.utcnow() + timedelta(minutes=5)


@respx.mock
async def test_no_scan_while_the_series_files_are_being_written(maker):
    from mangarr.jobs import tasks

    sid = await add_series(maker, "Busy")
    scans, library = kavita_with({"/data/manga/Busy": 3})
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    async with tasks.series_lock(sid):
        await kavita_sync.process_queue()
    assert scans == [] and library.call_count == 0
    assert (await row(maker, sid)).pending
    await make_due(maker)
    await kavita_sync.process_queue()
    assert scans == [3]


async def test_continuous_imports_cannot_postpone_the_scan_forever(maker):
    sid = await add_series(maker, "Steady")
    await kavita_sync.request_scan(sid)
    async with maker() as session:
        state = await session.get(KavitaSync, sid)
        state.first_requested_at = kavita_sync.utcnow() - timedelta(seconds=kavita_sync.MAX_DEFER_SECONDS - 2)
        await session.commit()
    await kavita_sync.request_scan(sid)  # yet another import
    due = kavita_sync._aware((await row(maker, sid)).due_at)
    assert due - kavita_sync.utcnow() < timedelta(seconds=kavita_sync.DEBOUNCE_SECONDS)


@respx.mock
async def test_an_import_during_a_scan_keeps_the_row_pending(maker, monkeypatch):
    sid = await add_series(maker, "Racing")
    mock_auth()
    mock_libraries()
    respx.post(f"{BASE}/api/Series/v2").mock(return_value=Response(200, json=[{"id": 8, "libraryId": 3}]))
    respx.post(f"{BASE}/api/Series/scan").mock(return_value=Response(200))
    real_scan = kavita.KavitaClient.scan_series

    async def import_lands(self, *args, **kwargs):
        await kavita_sync.request_scan(sid)  # a chapter lands mid-scan
        return await real_scan(self, *args, **kwargs)

    monkeypatch.setattr(kavita.KavitaClient, "scan_series", import_lands)
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    assert (await row(maker, sid)).pending


@respx.mock
async def test_a_stale_remembered_id_is_looked_up_again(maker):
    sid = await add_series(maker, "Renumbered")
    mock_auth()
    mock_libraries()
    respx.post(f"{BASE}/api/Series/scan").mock(return_value=Response(404))
    async with maker() as session:
        session.add(KavitaSync(series_id=sid, kavita_library_id=3, kavita_series_id=99,
                               pending=True, generation=1, attempts=0,
                               due_at=kavita_sync.utcnow() - timedelta(minutes=1)))
        await session.commit()
    await kavita_sync.process_queue()
    state = await row(maker, sid)
    assert state.kavita_series_id is None and state.attempts == 1 and state.pending


@respx.mock
async def test_ambiguous_library_is_reported_not_guessed(maker):
    sid = await add_series(maker, "Anything")
    mock_auth()
    respx.get(f"{BASE}/api/Library/libraries").mock(return_value=Response(200, json=[
        {"id": 1, "name": "A", "folders": ["/a/manga"]},
        {"id": 2, "name": "B", "folders": ["/b/manga"]},
    ]))
    library = respx.post(f"{BASE}/api/Library/scan").mock(return_value=Response(200))
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    state = await row(maker, sid)
    assert library.call_count == 0 and "map it in Settings" in state.last_error


@respx.mock
async def test_a_new_series_never_scans_the_series_its_alternate_title_names(maker):
    """Kavita has not seen "Berserk of Gluttony" yet; its alternate title
    "Berserk" names a different series that must not be scanned instead."""
    scans: list[int] = []
    lib_scan = _berserk_kavita(scans)
    respx.post(f"{BASE}/api/Series/v2").mock(return_value=Response(200, json=[]))
    sid = await add_series(maker, "Berserk of Gluttony", alt_titles="Boushoku no Berserk\nBerserk")
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    await kavita_sync.process_queue()
    assert scans == []
    assert lib_scan.calls[0].request.url.params["libraryId"] == "3"


async def test_notify_does_nothing_when_kavita_is_off(maker):
    kavita_sync.notify({**ENABLED, "kavita_enabled": "false"}, 1)
    await asyncio.sleep(0.05)
    async with maker() as session:
        assert (await session.scalars(select(KavitaSync))).all() == []


async def test_notify_never_raises_into_the_import_path(maker, monkeypatch, caplog):
    async def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(kavita_sync, "request_scan", broken)
    kavita_sync.notify(ENABLED, 1)
    await asyncio.sleep(0.05)
    assert "could not queue a Kavita scan" in caplog.text


async def test_import_path_queues_the_series(maker):
    from mangarr.jobs import tasks

    sid = await add_series(maker, "Queued")
    async with maker() as session:
        series = await tasks._load_series(session, sid)
    tasks._notify_kavita(ENABLED, series)
    await asyncio.sleep(0.1)
    state = await row(maker, sid)
    assert state.pending and state.reason == "import"



@respx.mock
async def test_a_series_that_becomes_busy_before_dispatch_is_deferred(maker, monkeypatch):
    """KAV-R01: the lock is checked again right before Kavita is asked."""
    from mangarr.jobs import tasks

    sid = await add_series(maker, "Late")
    scans, library = kavita_with({"/data/manga/Late": 4})
    real_libraries = kavita.KavitaClient.libraries
    lock = tasks.series_lock(sid)

    async def libraries_then_busy(self):
        result = await real_libraries(self)
        await lock.acquire()  # an import starts writing this series now
        return result

    monkeypatch.setattr(kavita.KavitaClient, "libraries", libraries_then_busy)
    await kavita_sync.request_scan(sid)
    await make_due(maker)
    try:
        await kavita_sync.process_queue()
    finally:
        lock.release()
    assert scans == [] and library.call_count == 0
    state = await row(maker, sid)
    assert state.pending and not state.last_error


async def test_drain_saves_requests_still_in_flight(maker):
    """KAV-R02: shutdown waits briefly for queued requests to be saved."""
    sid = await add_series(maker, "Draining")
    kavita_sync.notify(ENABLED, sid, "import")
    await kavita_sync.drain()
    assert (await row(maker, sid)).pending
